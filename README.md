<div align="center">

<img src=".github/images/ringaround.png" alt="Ringaround. Some shops only pick up the phone. We call them for you." width="820">

# Ringaround

**Ask Claude for something a local shop sells. An AI agent phones the shop, brings back a quote,
and orders once you approve.**

[Try the demo](#try-the-demo) · [How it works](#how-it-works) · [Testing guides](testing/README.md) · [Technical guide](code/README.md) · [Website](https://ringaround.vercel.app) · [Video](https://youtu.be/fSVqBBQYXeI)

Built for the Twilio Voice AI Hackathon · [MIT License](LICENSE)

</div>

## What it is

Many bakeries, florists and repair shops have no online store. The only way to order is to call.
Ringaround makes that call for you, without leaving your chat with Claude.

| Live call | Quote to approve |
| :---: | :---: |
| <img src=".github/images/card-live.png" alt="A card in Claude that shows the call line by line, with a button to hang up" width="400"> | <img src=".github/images/card-quote.png" alt="The same card after the call, with a price of $48 and a button to approve the order" width="400"> |

*Example cards, with a made up shop and conversation.*

## What it does

- **Finds local shops** in the Phoenix area, including ones that only take orders by phone.
- **Calls the shop you pick** and asks for the price, the ready time and any deposit.
- **Shows the call live** in Claude. If the shop has a question, you can answer it on the spot.
- **Orders only after your yes.** If the price or terms change, it stops and asks you again.
- **Follows up.** Ask to change the pickup time, cancel, or check if it is ready, and it calls again.
- **Handles real life.** It tries a missed call again, picks up when the shop calls back, and
  remembers what the shop told you before.

It always says that it is an AI, and it never pays for anything.

## Try the demo

> [!NOTE]
> **No real shop is ever called.** Search shows real shops, but every call rings **your own phone**,
> and you play the shop. Nothing real is ordered and it costs you nothing.

You need Claude with custom connectors, and a US or Canadian mobile. It takes about 10 minutes.

1. **Connect.** In Claude, open [connector settings](https://claude.ai/customize/connectors) and add
   a custom connector named `Ringaround (demo)` with this address:
   ```
   https://ringaround.vercel.app/mcp
   ```
2. **Sign up** with your own mobile number, because that is the phone that rings.
3. **Ask Claude:**
   > Find a bakery near me and get a quote for a dozen vanilla cupcakes for Friday at noon, under
   > $60. Any flavor of frosting is fine.
4. **Pick one shop, then answer your phone.** The call comes from +1 417 265 5803. Press 1 the first
   time, then answer as the shop and make up a price.
5. **Approve the quote** on the card. Your phone rings once more to place the order.

### Testing guides

Each guide has what to say and what you should see.

| Guide | What it covers |
| --- | --- |
| [Start here](testing/README.md) | What you need, and the limits of the demo |
| [1. Connect and search](testing/1-connect-and-search.md) | Signing up, finding shops, deleting your account |
| [2. Get a quote](testing/2-get-a-quote.md) | The first call, with a script for playing the shop |
| [3. Place an order](testing/3-place-an-order.md) | Approving a quote and the order call |
| [4. Edge cases](testing/4-edge-cases.md) | New prices, missed calls, questions during a call and more |
| [5. Follow up on an order](testing/5-follow-ups.md) | Changing, checking on and cancelling an order |

## How it works

```mermaid
flowchart LR
    you(["You"]) <--> claude["Claude<br/>chat and live call card"]
    claude <-->|"MCP"| ring["Ringaround<br/>on Vercel"]
    ring <--> data[("Supabase<br/>shops, quotes, orders")]
    ring <-->|"text"| twilio["Twilio<br/>ConversationRelay"]
    twilio <-->|"voice"| phone(["The shop's phone<br/>your own in the demo"])
    ring <-->|"what to say"| model["Claude API"]
```

1. You ask Claude, and Claude searches the shops through Ringaround.
2. You pick one, and Twilio places the call. It turns speech into text and text into speech.
3. A Claude model holds the conversation. Another one reads the transcript and writes down the quote.
4. You approve, and the agent calls back to order on exactly those terms.

The [technical guide](code/README.md) has the full architecture, the rules the agent follows, and
how to run it yourself.

## What is in this repo

| Folder | What it holds |
| --- | --- |
| [`code`](code) | The app, its database, its automated tests and the technical guide |
| [`testing`](testing) | Scripts and instructions for testing with your phone |

## License

[MIT](LICENSE). Listings come from [Overture Maps](https://overturemaps.org).
