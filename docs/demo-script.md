# Demo script

Ringaround is in demo mode. Search shows real shops, but no real shop is ever called. **Every call
rings your own phone, and you play the shop.** You can make up the price, the pickup time and
everything else.

Plan about 10 minutes. You need Claude with custom connectors, and a US or Canadian mobile with
the ringer on.

## 1. Connect

1. In Claude, open [connector settings](https://claude.ai/customize/connectors).
2. Add a custom connector named `Ringaround (demo)`, with the address
   `https://ringaround.vercel.app/mcp`.
3. Choose Connect and create an account. Enter **your own mobile number**, because that is the
   phone that rings.

## 2. Ask for something

Paste this into a new chat:

> Find a bakery near me and get a quote for a dozen vanilla cupcakes for Friday at noon, under $60.
> No other details, any flavor of frosting is fine.

Claude lists real shops, each marked `(demo)`, and asks which one to contact. Pick one:

> Contact the first one.

A card opens in the chat and shows the call as it happens.

## 3. Answer as the shop

Your phone rings from **+1 417 265 5803**. If you miss it, it rings once more about 5 minutes
later, or you can call that number back.

On the first call, a voice asks if you requested this demo. **Press 1.** Later calls skip this.
Pressing 9 stops all calls to your phone for good.

Then the agent waits for you to speak, the way a shop would. Say each line when it fits:

| The agent | You, as the shop |
| --- | --- |
| Waits for you to pick up | "Hello, good morning." |
| Says it is an AI and asks if this is the shop | "Yes, how can I help?" |
| Asks for the cupcakes and the price | "Sure. A dozen is 48 dollars." |
| Asks when they are ready | "Friday at 11 in the morning." |
| Asks about a deposit | "No deposit, just pay when you pick up." |
| Repeats the terms | "That's right." |

**What you should see:** the conversation on the card, line by line. A few seconds after you hang
up, the quote appears: $48, ready Friday at 11, no deposit.

## 4. Approve the order

1. On the card, choose **Approve order**, then **Call and order**. Or tell Claude "Yes, order it
   for $48."
2. Your phone rings again. Answer as the same shop.

| The agent | You, as the shop |
| --- | --- |
| Asks if the quote still holds | "Yes, still 48 dollars, Friday at 11." |
| Places the order | "Great, you're all set. The order number is 27." |

**What you should see:** the card says Ordered, with order number 27. Nothing real was ordered and
nobody has to be paid.

## 5. Follow up on the order

Try these one at a time in the same chat. Your phone rings for each one, and you are still the shop.

| Tell Claude | On the phone, say | What should happen |
| --- | --- | --- |
| "Can I pick up Saturday at 10 instead?" | "Sure, Saturday at 10 is fine." | The card says Order changed, ready Saturday at 10 |
| "Is my order ready?" | "Not yet, it will be done by 9 tomorrow." | You get that answer, and the order stays the same |
| "Cancel the order." | "There is a 10 dollar fee to cancel." | Nothing is cancelled. Claude tells you about the fee |
| "The fee is fine, cancel it." | "Okay, it's cancelled." | The card says Order cancelled |

Claude repeats what the agent will ask for and waits for your yes before a change or a cancellation.

## Other endings to try

Start a new request for each one.

| Do this on the call | What should happen |
| --- | --- |
| On the order call, say "It's 55 dollars now." | It orders nothing and brings you the new price |
| Say "We're out of vanilla, but I can do chocolate for 45." | It comes back as an offer you can accept or not |
| Ask "Do you want sprinkles?" while the card is on screen | The question appears on the card for you to answer |
| After a quote, tell Claude "Ask the second shop too." Give another price. | One more call, then Claude compares both quotes |
| Do not pick up | It rings once more about 5 minutes later |
| Say "Please don't call us again." | It apologizes and ends the call |

## Limits

- One shop at a time, because they all ring your phone. Ask for another shop after the first call.
- 10 quotes per person and 20 calls for everyone in 24 hours. If the day is full, Claude says so.
- After three calls where nobody pressed 1, there are no more for 24 hours.
- Shops are in the Phoenix area. Your phone can be anywhere in the United States or Canada.

When you are done, you can delete your account on the
[account page](https://ringaround.vercel.app/account).
