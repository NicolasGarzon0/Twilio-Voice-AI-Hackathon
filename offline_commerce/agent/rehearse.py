"""Play the business and hear how the agent handles you. Needs only ANTHROPIC_API_KEY.

uv run python -m offline_commerce.agent.rehearse "a dozen cupcakes" --needed-by "Friday noon"
"""

import argparse
import asyncio

from offline_commerce.agent.brief import Brief
from offline_commerce.agent.conversation import Action, CallAgent, HangUp, PressKeys, Say, Wait


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("item")
    parser.add_argument("--details")
    parser.add_argument("--needed-by")
    parser.add_argument("--business", default="Sunrise Bakery")
    parser.add_argument("--caller", default="Dana")
    args = parser.parse_args()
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
            case HangUp():
                print("[hangs up]")
                over = True

    agent = CallAgent(
        Brief(args.business, args.caller, args.item, args.details, args.needed_by),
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
