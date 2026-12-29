# Ringaround

An MCP server that lets Claude find local businesses, including the ones you can
only reach by phone. Built for the Twilio Voice AI Hackathon.

In this repo today: sign up, pick a metro area, connect Claude, search real businesses
in the Phoenix metro, and an AI agent that calls them for a quote and calls
back to order the one you approve. The agent
stays off until its keys are set.

**It runs as a demo.** Search covers real shops, but no real shop is ever called. Every call
rings your own phone, and you play the shop.

## Try the demo

You need Claude with custom connectors, and a US or Canadian mobile at hand. It takes about
10 minutes and costs you nothing.

1. In Claude, open [connector settings](https://claude.ai/customize/connectors), add a custom
   connector named `Ringaround (demo)` with the address `https://ringaround.vercel.app/mcp`, and
   choose Connect.
2. Create an account with **your own mobile number**, because that is the phone that rings.
3. Ask Claude: *"Find a bakery near me and get a quote for a dozen vanilla cupcakes for Friday at
   noon, under $60."* Pick one shop when it asks.
4. Your phone rings from +1 417 265 5803. On the first call, press 1 to confirm that you asked for
   it. Then answer as the shop and make up a price.
5. Approve the quote on the card in Claude. Your phone rings again for the order.

[docs/demo-script.md](docs/demo-script.md) has what to say at every step, what you should see, and
other endings to try.

## How it fits together

```mermaid
flowchart TB
    person(["You"])
    phone(["The shop's phone<br/>(your own in the demo)"])
    overture["Overture Maps<br/>and shop websites"]

    subgraph claude ["Claude"]
        chat["Chat"]
        card["Live call card"]
    end

    subgraph vercel ["Ringaround on Vercel"]
        pages["Sign up and<br/>approve Claude"]
        mcp["MCP server<br/>/mcp"]
        agent["Phone agent<br/>/twilio, /calls/due"]
    end

    subgraph supabase ["Supabase"]
        auth["Auth<br/>(OAuth server)"]
        db[("Postgres: listings, requests,<br/>calls, quotes, orders, limits")]
        cron["pg_cron<br/>every minute"]
    end

    twilio["Twilio Voice and<br/>ConversationRelay"]
    models["Claude API<br/>talks, then reviews the call"]

    person --> chat
    person --> pages
    chat -->|"search, request quotes, order"| mcp
    card -->|"watch, answer, approve"| mcp
    pages --> auth
    chat -->|"OAuth"| auth
    mcp -->|"the user's own token"| db
    mcp -->|"places the call"| twilio
    twilio <-->|"voice"| phone
    twilio <-->|"text over WebSocket"| agent
    agent <--> models
    agent -->|"transcript, quote, order"| db
    cron -->|"retries and later calls"| agent
    overture -->|"GitHub workflow"| db
```

| Piece | Where | What it does |
| --- | --- | --- |
| Web service | `offline_commerce/app.py` | Serves the MCP server at `/mcp` and the pages |
| MCP tools | `offline_commerce/mcp_server.py` | What Claude can call |
| Pages | `offline_commerce/static/` | Homepage, privacy policy, and signing up or approving Claude |
| Account deletion | `offline_commerce/account.py` | Deletes an account after the password is typed again |
| Database | `supabase/migrations/` | Tables, access rules and the search function |
| Business pipeline | `offline_commerce/ingest/overture.py` | Loads listings from Overture Maps |
| Calls | `offline_commerce/agent/voice.py` | Twilio's webhooks and the live conversation |
| Contact tools | `offline_commerce/agent/tools.py` | `request_quotes`, `ask_another_business`, `get_request`, `list_requests`, `place_order`, `follow_up_order`, `cancel_request` |
| Later calls | `offline_commerce/agent/later.py` | Retries, and calls that wait for opening hours |
| Live call card | `offline_commerce/agent/card.py`, `card.html` | Shows calls inside Claude as they happen |
| Website check | `offline_commerce/ingest/websites.py` | Verifies listings against their own websites |

Supabase Auth is the OAuth server. Claude registers itself, Supabase sends the
person to `/oauth/consent`, and the token Claude receives is the same token used
to query the database. Row level security therefore applies to everything a person
reads. Only the agent uses the secret key, because Twilio's requests have no user.

## How a call works

1. Claude calls `request_quotes`. `open_contact`, in the database, checks every limit
   and either opens the contact or says why not.
2. Twilio places the call and, when someone answers, connects it to `/twilio/relay`
   through [ConversationRelay](https://www.twilio.com/docs/voice/conversationrelay).
   Twilio converts between speech and text. We only exchange text.
3. `conversation.py` decides what to say, with a fast Claude model. The introduction and
   the goodbye are fixed words, so saying that it is an AI never depends on a model.
   Calls aim for 90 seconds: after two questions about one detail the model is told to move
   on, and after six questions, or 190 seconds, the code ends the call.
4. When the call ends, `review.py` has a stronger model read the transcript and save the
   quote. `get_request` returns it.

- **Memory.** `store.get_earlier` finds what the business told this customer in the last 30 days, on
  any request. The agent starts from that instead of asking again, and the review reads it too.
- **Other offers.** When a business offers something else than was asked for, that is a quote too,
  with `offered_instead` set. Ordering it orders that.
- **What the business asks for.** `customer_steps` holds what the customer has to do, such as sending
  a deposit. It comes first in the next step. The agent never does these.
- **Listening.** Nothing is said until a sentence is finished. If the business goes on before the
  agent has spoken, that response is dropped.
- **Voicemail.** The agent waits for the tone, then leaves a fixed message. Twilio reports the tone,
  and six quiet seconds count as one when it does not.

One business is called at a time. `ask_another_business` adds one to the same request, only when the
person asks for it and the last call has ended.

`request_quotes` refuses to call until the details, date and budget are given or the person said
any answer is fine, because nobody may be there to answer during the call. `results.py` compares the
offers in plain code: ready in time first, then the lowest price. It also gives every ending a
next step.

### The live call card

`request_quotes` and `place_order` open a card in Claude, built as an
[MCP App](https://claude.com/docs/connectors/building/mcp-apps/getting-started.md). The page is
one file with no dependencies, and it can reach nothing but our own tools. Four of those are
hidden from Claude, so only the person can press them:

- `watch_request` returns the state and the transcript. The card calls it every two seconds during
  a call. Between calls it slows down step by step to once a minute, but goes on until something is
  ordered, so a retry or a shop that calls back shows up by itself. While the card is on screen, the
  agent knows it can ask.
- `hang_up_call` ends one call. The review still reads what was said.
- `answer_question` replies to the agent during a call. The agent gets the `ask_customer` tool only
  while the card is open, at most twice per call, and waits 40 seconds before it moves on. It is not
  offered on an order call, whose terms are already approved.
- `approve_order` places the order at the quoted price, with the same checks as `place_order`.

The card also lists calls that wait for later, shows each one when it starts, and folds away the
calls that a later one replaced. What the shop asked the customer to do comes before the order
button. The card tells Claude about every change, but Claude reads that only with the person's next
message: an app
[cannot start a turn by itself](https://claude.com/docs/connectors/building/mcp-apps/send-messages).
So `live_card` and `card_is_open` tell Claude to leave the progress to the card.

Apps that cannot show cards, such as Claude Code, use `get_request` as before.

## How the demo works

Demo mode is on while `CONTACT_REAL_BUSINESSES` is not `true`.

- `request_quotes` calls the number in the person's own profile.
- Anyone can type any number at sign up. So the first call to a phone plays a fixed message and
  goes on only after someone presses 1. Pressing 9 blocks the number for good. After three calls
  that nobody confirmed in 24 hours, that person and that number get no more.
- Before the first call, Twilio Lookup has to place the number in the United States or Canada.
  Other countries share the +1 prefix and can cost far more.
- The server, its tools and every business it returns carry the label `(demo)`. Phone numbers and
  emails are left out of the search results, and the instructions tell Claude never to suggest
  contacting or paying the real shop.
- Businesses with the source `demo` are numbers of ours, for tests.

## How an order works

1. Claude shows the person one exact quote and, after a yes, calls `place_order` with the
   price they approved. `open_order` allows one order per request.
2. The agent calls the number that gave the quote and asks if the terms still hold. It can only
   accept through `accept_offer`, where code refuses a higher price or changed terms and says
   fixed words to place the order.
3. The review records the confirmation. If the terms changed, nothing is ordered and the new
   terms come back as a quote that can be approved. If the call dropped after the agent
   accepted, the result is `unclear` and nothing else can be ordered for that request.

The agent never pays or gives payment details. The person pays the business directly.

### After the order

`follow_up_order` calls the shop about an order it already has: to change it, cancel it or check on
it. The agent settles only what the person asked for. When the shop wants a fee or offers something
else, the order stays as it was and the person decides. It also clears up an `unclear` order: if the
shop says it has none, the quote can be ordered again. At most five of these calls go out per order
in 24 hours. They are not tried again by themselves, but a shop that missed one can call back.

## Calls that happen later

- **Missed calls.** When nobody answers, or voicemail does, `plan_retry` plans one more try an
  hour later, or 5 minutes later in a rehearsal. Someone who picks up and hangs up is left alone.
- **Closed businesses.** Outside 8 AM to 8 PM their time, `plan_if_closed` plans the call for the
  next morning at 10, as we have no opening hours. A retry stays between 10 AM and 8 PM too.
- **What makes the call.** A job in the database (`pg_cron`) runs every minute. When something
  is due it posts to `/calls/due`, and the call goes through the same limits as any other. A
  call that is 3 hours late is dropped.

When a business calls our number back, `open_callback` looks for a call of the last 7 days to
that number with something left to finish. If there is one, the agent answers and finishes the
quote, or the order while its next try is still planned. Otherwise the caller hears a short
message. Pressing 1 stops our calls in both cases.

### Rules it enforces

- Real businesses are called only on numbers Twilio identifies as landlines, because US
  robocall rules (47 CFR 64.1200) cover AI voices and need prior consent for mobiles.
- 8 AM to 8 PM in the business's time zone, and twice per number in 24 hours at most. A call that
  places an order does not count against the twice.
- 10 quotes per person in 24 hours. Retries, callbacks and orders do not count.
- 20 calls overall in 24 hours, of any kind, which caps a day near $7.
- A quote can be ordered for 7 days.
- Pressing 1 when calling back, or asking during a call, blocks a number for good.

## Deleting an account

The database erases a person's requests, transcripts, quotes and orders as part of deleting
the user (`erase_request` in the migrations). A bare contact row stays, because the daily
limits count those rows. If you add a table or column with something personal about a
contact or request, empty it in that function too.

## Run it locally

You need Docker, [uv](https://docs.astral.sh/uv/) and the
[Supabase CLI](https://supabase.com/docs/guides/local-development).

```bash
supabase start
cp .env.example .env    # paste the publishable key that supabase start printed
export SUPABASE_DB_URL=postgresql://postgres:postgres@127.0.0.1:54322/postgres
uv run --group ingest python -m offline_commerce.ingest.overture
uv run uvicorn offline_commerce.app:app --reload
```

To hear how the agent handles you without a phone or Twilio, play the business in a
terminal. It needs only `ANTHROPIC_API_KEY`:

```bash
uv run python -m offline_commerce.agent.rehearse "a dozen cupcakes" --needed-by "Friday noon"
```

Add `--order-at 40 --ready-by "Friday at 10"` to rehearse the call that places the order.

Open <http://127.0.0.1:8000>. Run the tests with `uv run --group ingest pytest`.

## Hosted setup

**GitHub.** The `Database` workflow applies migrations and loads businesses. It
needs one secret, `SUPABASE_DB_URL`: the session pooler connection string, with
any special characters in the password percent-encoded.

**Vercel.** `production.env` holds the public values, and environment variables override
it. The agent turns on once all five of these are set as sensitive variables for
Production, followed by a redeploy:

| Variable | Where to find it |
| --- | --- |
| `SUPABASE_SECRET_KEY` | Supabase, Project Settings, API Keys |
| `ANTHROPIC_API_KEY` | Claude Console, API Keys |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio Console home page |
| `TWILIO_PHONE_NUMBER` | The number you bought, as `+16025550100` |

Leave `CONTACT_REAL_BUSINESSES` unset to run as a demo.

**Twilio.**

1. Upgrade the account. Trials cannot use ConversationRelay.
2. Accept the AI and ML features addendum, under Voice, Settings, Privacy & Security.
3. Buy a US local number with voice.
4. In the number's settings, point incoming calls to
   `{PUBLIC_URL}/twilio/voice/inbound` as a POST webhook.

**Supabase dashboard**, under Authentication:

1. URL Configuration: set the Site URL to `PUBLIC_URL`.
2. OAuth Server: enable it, set the authorization path to `/oauth/consent`, and
   allow dynamic client registration.
3. Sign In / Providers, Email: turn off Confirm email. With it on, signup stops
   at an inbox instead of returning to Claude.

**Claude.** Add `{PUBLIC_URL}/mcp` as a custom connector.

## Add a metro

Add a row to `metros`, with its time zone, and its cities to `cities` in a new
migration, then run the pipeline with `--metro`. The dropdown reads from the database.

## Data

Listings come from the [Overture Maps](https://overturemaps.org) places dataset.
They cover names, categories and contact details, not products or prices.

Overture includes closed and repeated businesses, so the loader keeps only listings
marked open, with a phone number, a confidence of 0.75 or more and no sign of being
a repeat or years out of date. The rest are deleted on each load.

Overture names the brand of only some branches, so `mark_chains` marks the rest. A name
with six or more listings in the metro counts as a chain. Search leaves chains out by default.

The website check then opens each listing's own site. A listing is verified when the
site shows its name with its phone or address, and counts as verified for 90 days.
Listings whose site is gone, for sale, unrelated, in another state or announcing a
closure on two checks in a row are deleted. `rejected_listings` remembers them for 180
days so the next load does not bring them back. It covers bakeries, dessert shops,
florists and gift shops so far. To add a category, extend `CATEGORIES`. To see the
verdicts without saving them, run it with `--dry-run`.

## License

[MIT](LICENSE). The typeface and the Supabase client in `offline_commerce/static/vendor`
keep their own licenses, next to them.
