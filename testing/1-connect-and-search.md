# 1. Connect and search

[All guides](README.md) · Next: [2. Get a quote](2-get-a-quote.md)

No calls are made in this guide.

## Connect

1. In Claude, open [connector settings](https://claude.ai/customize/connectors).
2. Add a custom connector named `Ringaround (demo)`, with the address
   `https://ringaround.vercel.app/mcp`.
3. Choose Connect and create an account. Enter **your own mobile number**, because that is the
   phone that rings.
4. Approve the connection.

**What you should see:** you return to Claude, and the connector is connected.

## Search

Start a new chat for these.

| Say this to Claude | What should happen |
| --- | --- |
| "Find a bakery near me." | Claude suggests Butterquill Bakery. It can also list real shops in the Phoenix area. Each is marked `(demo)`. Butterquill is made up |
| "Find a florist in Tempe." | Shops around Tempe, with their distance |
| "Find a florist in Chicago." | Claude says that Chicago is not covered yet |
| "What is that shop's phone number and address?" | Claude does not give them, because real shops are not part of the demo |

Claude should never state a price or say that something is in stock before a call.

## Delete your account

Do this last, when you are done testing.

1. Sign in on the [account page](https://ringaround.vercel.app/account).
2. Choose **Delete account** and type your password.

**What you should see:** the homepage, with a note that your account was deleted. Your requests,
quotes and transcripts are erased, and Claude is disconnected.
