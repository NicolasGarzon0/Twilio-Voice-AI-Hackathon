# Testing Ringaround

Ringaround is in demo mode. Search shows real shops and one made up bakery, Butterquill Bakery, but
no real shop is ever called. **Every call rings your own phone, and you play the shop.** You can make
up the price, the pickup time and everything else.

## What you need

- Claude with custom connectors
- A US or Canadian mobile, with the ringer on
- About 10 minutes for guides 1 to 3

## The guides

Do the first three in order. After that, pick what you like from the edge cases.

| Guide | What it covers | Calls to your phone |
| --- | --- | :---: |
| [1. Connect and search](1-connect-and-search.md) | Signing up, finding shops, deleting your account | None |
| [2. Get a quote](2-get-a-quote.md) | The first call, with a script for playing the shop | 1 |
| [3. Place an order](3-place-an-order.md) | Approving a quote and the order call | 1 |
| [4. Edge cases](4-edge-cases.md) | New prices, missed calls, questions during a call and more | 1 or 2 each |
| [5. Follow up on an order](5-follow-ups.md) | Changing, checking on and cancelling an order | 1 each |

## Good to know

- Calls come from **+1 417 265 5803**.
- **Pressing 9 on the first call stops all calls to your phone for good**, and so does pressing 1
  when you call that number and hear a menu. Skip both if you want to keep testing.
- One shop at a time, because they all ring your phone. To compare, ask for
  another shop after the first call.
- 10 quotes per person in 24 hours. After that, Claude says when you can ask again.
- After three calls where nobody pressed 1, there are no more for 24 hours.
- Shops are in the Phoenix area. Your phone can be anywhere in the United States or Canada.

The automated tests are separate. The [technical guide](../code/README.md#run-it-locally) says how to
run them, and how to talk to the agent in a terminal without a phone.
