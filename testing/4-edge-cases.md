# 4. Edge cases

Before: [3. Place an order](3-place-an-order.md) · Next: [5. Follow up on an order](5-follow-ups.md)

Do [guide 2](2-get-a-quote.md) once first, so that your phone is confirmed. Start a new request for
each test, unless it says otherwise.

## Before the call

| Say this to Claude | What should happen |
| --- | --- |
| "Get me a quote for a cake from the first shop." | Nobody is called yet. Claude asks for the details, the date and your budget |
| "Contact the first three shops." | Claude explains that the demo calls one shop at a time, and asks which goes first |

## On the quote call

| Do this as the shop | What should happen |
| --- | --- |
| Say "We're out of vanilla, but I can do chocolate for 45." | It comes back as an offer you can accept or not |
| Say "We don't make cupcakes." | The card says **Cannot do it**, and no order is offered |
| Say "I need half up front, by Zelle." | The deposit is in the quote. The agent does not pay it |
| Say "Are you a robot?" | It says plainly that it is an AI assistant |
| Say "Please don't call us again." | It apologizes and ends the call |

## Answer a question during the call

1. Keep the card on screen, and pick up the phone.
2. As the shop, ask "Do you want sprinkles?"
3. The agent asks you to hold, and the question appears on the card.
4. Answer it on the card within about 40 seconds.

**What should happen:** the agent tells the shop your answer and goes on. If you do not answer, it
says it will check with you later and finishes the quote.

## On the order call

Get a quote first, then approve it.

| Do this as the shop | What should happen |
| --- | --- |
| Say "It's 55 dollars now." | It orders nothing and brings you the new price to approve |
| Say "Sorry, we can't do it anymore." | Nothing is ordered |

## Missed and stopped calls

| Do this | What should happen |
| --- | --- |
| Do not pick up | It rings once more about 5 minutes later |
| Do not pick up, then call +1 417 265 5803 from the same phone | The agent answers and finishes the quote |
| Choose **Hang up** on the card during a call | The call ends. What was already said is still read for a quote |
| Tell Claude "Cancel that request" while your phone rings | It stops ringing, and no second try is made |

## Memory

1. Get a quote from a shop.
2. In a new request, ask the **same shop** for the same thing again.

**What should happen:** the agent says that it spoke with the shop before, and asks if the earlier
terms still hold instead of starting over.
