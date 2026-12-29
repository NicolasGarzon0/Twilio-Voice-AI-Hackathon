"""Play the business and hear how the agent handles you. Needs only ANTHROPIC_API_KEY.

uv run python -m offline_commerce.agent.rehearse "a dozen cupcakes" --needed-by "Friday noon"
"""

import argparse
import asyncio

from offline_commerce.agent.brief import Brief, Order
from offline_commerce.agent.conversation import (
    AcceptOffer,
    Action,
    CallAgent,
    HangUp,
    PressKeys,
    Say,
    Voicemail,
    Wait,
)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("item")
    parser.add_argument("--details")
    parser.add_argument("--needed-by")
    parser.add_argument("--business", default="Sunrise Bakery")
    parser.add_argument("--caller", default="Dana")
    parser.add_argument("--order-at", type=float, help="Place an order at this approved price")
    parser.add_argument("--ready-by", help="The approved ready time, with --order-at")
    args = parser.parse_args()
    order = None if args.order_at is None else Order(args.order_at, ready_by=args.ready_by)
    over = False

    async def act(action: Action) -> None:
        nonlocal over
        match action:
            case Say(text, last):
                print(text, end="\n" if last else "", flush=True)
            case PressKeys(digits):
                print(f"[presses {digits}]")
            case Wait():
                print("[waits]")
            case Voicemail():
                print("[waits for the tone]")
                await agent.leave_message()
            case AcceptOffer():
                print("[accepts the offer]")
            case HangUp():
                print("[hangs up]")
                over = True

    agent = CallAgent(
        Brief(args.business, args.caller, args.item, args.details, args.needed_by, order=order),
        callback_number="+16025550100",
        act=act,
        record=lambda line: None,
    )
    print("The phone rings. Answer it, or press enter to stay silent.")
    while not over:
        words = (await asyncio.to_thread(input, "you> ")).strip()
        if words:
            await agent.hear(words)
        elif not agent.introduced:
            await agent.introduce()
        else:
            await agent.check_in()


if __name__ == "__main__":
    asyncio.run(main())
