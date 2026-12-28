# Ringaround

The name is a placeholder. It appears on the account pages, in the MCP server and
in `production.env`.

An MCP server that lets Claude find local businesses, including the ones you can
only reach by phone or email. Built for the Twilio Voice AI Hackathon.

Phase 1, in this repo today: sign up, pick a metro area, connect Claude, search real
businesses in the Phoenix metro. Phase 2 adds the agent that contacts them.

## How it fits together

| Piece | Where | What it does |
| --- | --- | --- |
| Web service | `offline_commerce/app.py` | Serves the MCP server at `/mcp` and the account pages |
| MCP tools | `offline_commerce/mcp_server.py` | What Claude can call |
| Account pages | `offline_commerce/static/` | Sign up, choose a metro, approve Claude |
| Database | `supabase/migrations/` | Tables, access rules and the search function |
| Business pipeline | `offline_commerce/ingest/overture.py` | Loads listings from Overture Maps |
| Website check | `offline_commerce/ingest/websites.py` | Verifies listings against their own websites |

Supabase Auth is the OAuth server. Claude registers itself, Supabase sends the
person to `/oauth/consent`, and the token Claude receives is the same token used
to query the database. Row level security therefore applies to every tool call,
and the web service holds no privileged key.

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

Open <http://127.0.0.1:8000>. Run the tests with `uv run --group ingest pytest`.

## Hosted setup

**GitHub.** The `Database` workflow applies migrations and loads businesses. It
needs one secret, `SUPABASE_DB_URL`: the session pooler connection string, with
any special characters in the password percent-encoded.

**Vercel.** Nothing to set. `production.env` holds the three public values the web
service needs, and environment variables override it.

**Supabase dashboard**, under Authentication:

1. URL Configuration: set the Site URL to `PUBLIC_URL`.
2. OAuth Server: enable it, set the authorization path to `/oauth/consent`, and
   allow dynamic client registration.
3. Sign In / Providers, Email: turn off Confirm email. With it on, signup stops
   at an inbox instead of returning to Claude.

**Claude.** Add `{PUBLIC_URL}/mcp` as a custom connector.

## Add a metro

Add a row to `metros` and its cities to `cities` in a new migration, then run the
pipeline with `--metro`. The dropdown reads from the database.

## Data

Listings come from the [Overture Maps](https://overturemaps.org) places dataset.
They cover names, categories and contact details, not products or prices.

Overture includes closed and repeated businesses, so the loader keeps only listings
marked open, with a phone number, a confidence of 0.75 or more and no sign of being
a repeat or years out of date. The rest are deleted on each load.

The website check then opens each listing's own site. A listing is verified when the
site shows its name with its phone or address, and counts as verified for 90 days.
Listings whose site is gone, for sale, unrelated, in another state or announcing a
closure stay in the database but out of search. It covers bakeries, dessert shops,
florists and gift shops so far. To add a category, extend `CATEGORIES`. To see the
verdicts without saving them, run it with `--dry-run`.
