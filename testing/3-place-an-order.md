# 3. Place an order

Before: [2. Get a quote](2-get-a-quote.md) · Next: [4. Edge cases](4-edge-cases.md)

You need a quote from guide 2. A quote can be ordered for 7 days.

## Approve

On the card, choose **Approve order at $48**, then **Call and order**. Or tell Claude "Yes, order it
for $48."

## Answer as the same shop

Your phone rings again.

| The agent | You, as the shop |
| --- | --- |
| Says who it is calling for | "Yes, hello." |
| Asks if the quote still holds | "Yes, still 48 dollars, Friday at 11." |
| Places the order | "Great, you're all set. The order number is 27." |

## What you should see

- The card says **Ordered**, with order number 27.
- Nothing real was ordered and nobody has to be paid.

## Follow up on the order

Try these one at a time in the same chat. Your phone rings for each one, and you are still the shop.

| Tell Claude | On the phone, say | What should happen |
| --- | --- | --- |
| "Can I pick up Saturday at 10 instead?" | "Sure, Saturday at 10 is fine." | The card says Order changed, ready Saturday at 10 |
| "Is my order ready?" | "Not yet, it will be done by 9 tomorrow." | You get that answer, and the order stays the same |
| "Cancel the order." | "There is a 10 dollar fee to cancel." | Nothing is cancelled. Claude tells you about the fee |
| "The fee is fine, cancel it." | "Okay, it's cancelled." | The card says Order cancelled |

Claude repeats what the agent will ask for and waits for your yes before a change or a cancellation.
At most five of these calls go out for one order in 24 hours.

## Also try

| Do this | What should happen |
| --- | --- |
| Ask Claude to order the same quote again | It refuses, because the request was already ordered |
