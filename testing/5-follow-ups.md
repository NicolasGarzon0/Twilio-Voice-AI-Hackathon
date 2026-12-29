# 5. Follow up on an order

Before: [4. Edge cases](4-edge-cases.md) · [All guides](README.md)

You need an order from [guide 3](3-place-an-order.md). Stay in the same chat, and try these one at a
time. Your phone rings for each one, and you are still the shop.

| Tell Claude | On the phone, say | What should happen |
| --- | --- | --- |
| "Can I pick up Saturday at 10 instead?" | "Sure, Saturday at 10 is fine." | The agent repeats it once and hangs up. The card shows only Saturday at 10 as the ready time |
| "Is my order ready?", then "Yes, call them." | "Not yet, it will be done by 9 tomorrow." | Before the call, Claude tells you the time on record and offers to call. After it, you get the new answer |
| "Cancel the order." | "There is a 10 dollar fee to cancel." | Nothing is cancelled. Claude tells you about the fee |
| "The fee is fine, cancel it." | "Okay, it's cancelled." | The card says Order cancelled |

Claude repeats what the agent will ask for, and waits for your yes before a change or a cancellation.

## Good to know

- If the shop wants a fee or offers something else, your order stays as it was until you decide.
- At most five of these calls go out for one order in 24 hours.
- A cancelled order stays cancelled. To buy again, start a new request.
