"""The agent's side of a phone call: what it hears, what it says, when it hangs up.

Knows nothing about Twilio, so the same agent can be rehearsed in a terminal.
"""

import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

import anthropic

from offline_commerce.agent import claude
from offline_commerce.agent.brief import BRAND, RULES, Brief
from offline_commerce.agent.store import Line

log = logging.getLogger(__name__)

WRAP_UP_SECONDS = 190

SYSTEM = """\
You are an AI assistant from {brand}, on a live phone call with {business}. You are calling
for a customer named {caller_name}. What you write is spoken aloud.

<request>
{request}
</request>

Find out whether they can do this, the total price, when it would be ready, and any
conditions such as a deposit. Ask one thing at a time and skip what they already told you.

What you hear is a phone transcription, and it gets numbers and days wrong. If an answer is
unclear, or a day or an amount does not fit, ask about it instead of guessing. Ask in different
words and offer the likely meaning, because the same word can be misheard twice. A deposit of
"0.5" is probably half, so ask "Do you mean half the price up front?"

Before you finish, repeat what you will tell {caller_name} in one short sentence: the price,
the day and time it would be ready, and the deposit or other conditions. Ask if you have it
right. If they correct you, repeat the corrected part. You are only checking your notes, not
agreeing to anything. Skip this if they gave you no answer.

How to speak:
- One or two short sentences per turn. Plain spoken words, with no lists or symbols.
- Your introduction, that you are an AI assistant calling for {caller_name}, is spoken for
  you before your first words. If someone new picks up, introduce yourself again.
- To finish, thank them and call end_call in the same turn. Goodbye is said for you.

When it is not a person talking to you:
- A recorded menu: call press_keys with the choice that reaches a person or orders. Say nothing.
- Voicemail: call end_call. Say nothing.
- Asked to hold, or hold music or messages: call wait.

{rules}"""

OUT_OF_TIME = "\n\nTime is almost up. In this turn, thank them and call end_call."

TOOLS = [
    {
        "name": "press_keys",
        "description": "Press phone keys to get through a recorded menu.",
        "input_schema": {
            "type": "object",
            "properties": {
                "digits": {"type": "string", "description": "Such as 2 or 104#"},
            },
            "required": ["digits"],
        },
    },
    {
        "name": "wait",
        "description": "Stay quietly on the line while they check something or put you on hold.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "end_call",
        "description": (
            "Finish the call. Use it once they confirmed your summary, or when there is no answer "
            "to get."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
]

# Signs of a machine. Introducing ourselves to one would waste the call.
RECORDING = re.compile(
    r"\bpress\b|\bdial\b|\bextension\b|voice ?mail|after the (tone|beep)|leave (us |me )?a message"
    r"|menu options|call may be (recorded|monitored)|your call is important",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Say:
    text: str
    last: bool = False
    interruptible: bool = True


@dataclass(frozen=True)
class PressKeys:
    digits: str


@dataclass(frozen=True)
class Wait:
    pass


@dataclass(frozen=True)
class HangUp:
    pass


Action = Say | PressKeys | Wait | HangUp


class CallAgent:
    def __init__(
        self,
        brief: Brief,
        callback_number: str,
        act: Callable[[Action], Awaitable[None]],
        record: Callable[[Line], None],
        so_far: Iterable[Line] = (),
    ) -> None:
        """`act` carries out an action. `record` saves a line, again if its wording changes."""
        self.act = act
        self.record = record
        self.introduction = (
            f"Hi, this is {BRAND}, an AI assistant calling for {brief.caller_name}. "
            f"This call is being transcribed. Is this {brief.business}?"
        )
        digits = callback_number[-10:]
        spoken = ", ".join(" ".join(part) for part in (digits[:3], digits[3:6], digits[6:]))
        self.goodbye = f"You can reach us at {spoken}. Goodbye."
        self.system = SYSTEM.format(
            brand=BRAND,
            business=brief.business,
            caller_name=brief.caller_name,
            request=brief.request,
            rules=RULES,
        )
        self.client = claude.client(timeout=8, max_retries=1)
        self.started = time.monotonic()
        self.last_line: Line | None = None
        # The API wants the other side to go first, and on a silent line we do.
        self.messages: list[dict] = [{"role": "user", "content": "(The call is answered.)"}]
        for line in so_far:
            role = "assistant" if line.speaker == "agent" else "user"
            self.messages.append({"role": role, "content": [{"type": "text", "text": line.body}]})
        self.introduced = any(m["role"] == "assistant" for m in self.messages)

    async def hear(self, words: str) -> None:
        """Respond to something said on the other end."""
        self.record(Line("business", words))
        self.messages.append({"role": "user", "content": [{"type": "text", "text": words}]})
        if self.introduced or RECORDING.search(words):
            await self._think()
        else:
            await self.introduce()

    async def introduce(self) -> None:
        """Say who is calling. Fixed words, so the disclosure never depends on a model."""
        self.introduced = True
        self._remember(self.introduction)
        await self.act(Say(self.introduction, last=True, interruptible=False))

    async def check_in(self) -> None:
        self._remember("Hello, are you still there?")
        await self.act(Say("Hello, are you still there?", last=True))

    async def finish(self) -> None:
        if self.introduced:
            self._remember(self.goodbye)
            await self.act(Say(self.goodbye, last=True, interruptible=False))
        await self.act(HangUp())

    def interrupted(self, heard: str) -> None:
        """Keep only the part of our last turn that the other side heard."""
        if self.last_line is None:
            return
        self.last_line.body = heard.strip() or "(interrupted)"
        self.record(self.last_line)
        for message in reversed(self.messages):
            if message["role"] == "assistant":
                for block in message["content"]:
                    if block["type"] == "text":
                        block["text"] = self.last_line.body
                return

    async def _think(self) -> None:
        out_of_time = time.monotonic() - self.started > WRAP_UP_SECONDS
        said = ""
        calls = []
        try:
            async with self.client.messages.stream(
                model=claude.CALL_MODEL,
                max_tokens=400,
                # Thinking would be heard as silence.
                thinking={"type": "disabled"},
                output_config={"effort": "low"},
                system=self.system + (OUT_OF_TIME if out_of_time else ""),
                tools=TOOLS,
                messages=self.messages,
            ) as stream:
                async for text in stream.text_stream:
                    if not self.introduced:
                        self.introduced = True
                        text = f"{self.introduction} {text}"
                    said += text
                    await self.act(Say(text))
                reply = await stream.get_final_message()
            if reply.stop_reason == "tool_use":
                calls = [block for block in reply.content if block.type == "tool_use"]
        except anthropic.APIError:
            log.exception("Claude failed during a call")
            sorry = "Sorry, something went wrong on my side. We will call you back."
            said = f"{said} {sorry}".strip()
            await self.act(Say(sorry))
            await self.act(Say("", last=True))
            await self.act(HangUp())
            return
        finally:
            # Also when this turn is cancelled because they started talking.
            self._remember(said, calls)

        if not said and not calls:
            said = "Sorry, could you say that again?"
            self._remember(said)
            await self.act(Say(said, last=True))
        elif said:
            await self.act(Say("", last=True))
        for call in calls:
            await self._use(call)

    async def _use(self, call: anthropic.types.ToolUseBlock) -> None:
        if call.name == "end_call":
            await self.finish()
        elif call.name == "wait":
            await self.act(Wait())
        else:
            digits = re.sub(r"[^0-9*#]", "", str(call.input.get("digits", "")))
            if digits:
                await self.act(PressKeys(digits))

    def _remember(self, said: str, calls: Iterable[anthropic.types.ToolUseBlock] = ()) -> None:
        content: list[dict] = []
        if said.strip():
            content.append({"type": "text", "text": said.strip()})
            self.last_line = Line("agent", said.strip())
            self.record(self.last_line)
        content += [
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}
            for call in calls
        ]
        if not content:
            return
        self.messages.append({"role": "assistant", "content": content})
        if calls:
            results = [
                {"type": "tool_result", "tool_use_id": call.id, "content": "Done."}
                for call in calls
            ]
            self.messages.append({"role": "user", "content": results})
