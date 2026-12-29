"""The agent's side of a phone call: what it hears, what it says, when it hangs up.

Knows nothing about Twilio, so the same agent can be rehearsed in a terminal.
"""

import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import anthropic

from offline_commerce.agent import claude
from offline_commerce.agent.brief import (
    BRAND,
    ORDER_RULE,
    QUOTE_RULE,
    RULES,
    Brief,
    dollars,
    spoken_date,
)
from offline_commerce.agent.store import Line

log = logging.getLogger(__name__)

# Calls should take about 90 seconds. People hang up on an AI that keeps asking.
HURRY_SECONDS = 70
WRAP_UP_SECONDS = 190
# Turns that ask something, not counting the fixed words. After these the call is ended.
MAX_QUESTIONS = 6
# How often one detail may be asked about, the first time included.
MAX_REPEATS = 2

SYSTEM = """\
You are an AI assistant from {brand}, on a live phone call with {business}. You are calling
for a customer named {caller_name}. What you write is spoken aloud.

Today is {today}. Use it to work out dates such as "tomorrow" or "next Friday", and say the
date as well as the day when you repeat one back.

<request>
{request}
</request>

{task}

What you hear is a phone transcription, and it gets numbers and days wrong. If an answer is
unclear, or a day or an amount does not fit, ask about it instead of guessing. Ask in different
words and offer the likely meaning, because the same word can be misheard twice. A deposit of
"0.5" is probably half, so ask "Do you mean half the price up front?" "Sale" or "cell" as a way
to pay is probably Zelle.

Ask about the same detail twice at most. If it is still unclear, say you will let {caller_name}
know to check it, and move on. Never settle on a name you cannot make sense of, even if they
say yes to it.

Keep the call under 90 seconds. Never ask for something they already said, and only ask what
{caller_name} needs to decide. Do not ask about design, size, order deadlines or changes unless
the request mentions them.

How to speak:
- One or two short sentences per turn. Plain spoken words, with no lists or symbols.
- Do not repeat an answer back as you go, or thank them for each one.
- Your introduction, that you are an AI assistant calling for {caller_name}, is spoken for
  you before your first words. If someone new picks up, introduce yourself again.
- Never round an amount: half of $65 is $32.50. Never add "this" or "next" to a day.
- To finish, thank them and call end_call in the same turn. Never say goodbye yourself, because
  our phone number and a goodbye are said for you right after.

When it is not a person talking to you:
- A recorded menu: call press_keys with the choice that reaches a person or orders. Say nothing.
- Voicemail: call end_call. Say nothing.
- Asked to hold, or hold music or messages: call wait.

{rules}"""

QUOTE_TASK = """\
Get the answers in two questions, and leave out what they already told you:
1. Say what {caller_name} needs and for when, and ask if they can do it and what the total would
   be with tax.
2. Ask when it would be ready, and if they need a deposit, how it is paid.

Before you finish, repeat what you will tell {caller_name} in one short sentence: the price,
the day and time it would be ready, and the deposit or other conditions. Ask if you have it
right. If they correct you, repeat the corrected part. You are only checking your notes, not
agreeing to anything. Skip this if they gave you no answer."""

ORDER_TASK = """\
They already gave a quote on an earlier call. {caller_name} approved it, and you are calling back
to place the order on exactly these terms:

<approved>
{terms}
</approved>

First say that you are calling back to place an order {caller_name} got a quote for, and what
it is for. Then state the approved price, ready time and conditions in one sentence, and ask if
that still works.

- If it does, call accept_offer with the full price they gave, taxes and fees included. It places
  the order in fixed words and asks them to confirm. If they need a name, it is {caller_name}.
- If anything is different, even slightly, do not accept. Ask for the new price, ready time and
  conditions, repeat them once to check, say you will ask {caller_name}, and finish the call.
- After accepting, wait until they confirm that they have the order. Ask if the customer needs
  an order number or anything else for pickup, then finish the call."""

CALLBACK = """\
They are calling you back, after you tried to reach them. What came of your last call: {earlier}
Skip what they already told you. If nothing is missing, ask what has changed, and note only that.

"""

HURRY = """

The call has taken over a minute. Skip what is not essential, and go to your last question."""

ASKED_ENOUGH = """

You already asked about {topics} twice. Do not ask about it again, even in other words. If it is
still unclear, {caller_name} will check it. Move on."""

LAST_QUESTION = """

You can ask one more question on this call, so make it the one that checks your notes."""

CLOSING = """

The call ends after this turn. Ask nothing more. If something is unclear, say that {caller_name}
will check it. Thank them and call end_call."""

# What a question is about, to notice when one detail is asked about again and again.
TOPICS = {
    "how to pay": r"\bpa(y|id)|zelle|venmo|cash app|credit card",
    "the price": r"\bprice|\bcosts?\b|\btotal\b|how much",
    "when it is ready": r"\bready\b|what (time|day)",
}
STILL_THERE = "Hello, are you still there?"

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

ACCEPT_OFFER = {
    "name": "accept_offer",
    "description": (
        "Place the order. Use it once the business said on this call that the approved terms "
        "still work. The words that place the order are said for you."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "total_price": {
                "type": "number",
                "description": "The full price in dollars they gave on this call",
            },
            "same_terms": {
                "type": "boolean",
                "description": (
                    "False if the item, ready time, deposit or any condition differs from what "
                    "was approved, or something was added"
                ),
            },
        },
        "required": ["total_price", "same_terms"],
    },
}

# How many times one call can stop to ask the customer, and the time that has to be left for it.
MOST_QUESTIONS = 2
QUESTION_SECONDS = 60

ASK_CUSTOMER = {
    "name": "ask_customer",
    "description": (
        "Ask the customer something while the business stays on the line. The customer is watching "
        "this call and can answer within seconds. Use it only when the business cannot do exactly "
        "what was asked, or needs a choice your request does not settle, and the answer changes "
        "the quote. Say nothing yourself: the business is told for you to hold a moment. The "
        "answer arrives later as a message in brackets."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": (
                    "One short question that makes sense to someone who did not follow the call, "
                    "such as: They only have vanilla. Is that fine?"
                ),
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Two or three likely answers, a few words each",
            },
        },
        "required": ["question", "options"],
    },
}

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


@dataclass(frozen=True)
class AcceptOffer:
    """The order is about to be placed. Carried out before the words are spoken."""


@dataclass(frozen=True)
class AskCustomer:
    """Show the customer a question. The answer comes back through `learn` and `respond`."""

    question: str
    options: list[str]


Action = Say | PressKeys | Wait | HangUp | AcceptOffer | AskCustomer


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
        self.caller_name = brief.caller_name
        # A long request is explained in the next turn instead.
        item = brief.item if len(brief.item) <= 80 else "something a customer needs"
        purpose = f"an order for {item}" if brief.order else f"a quote for {item}"
        if brief.they_called:
            self.introduction = (
                f"Thank you for calling back. This is {BRAND}, an AI assistant calling for "
                f"{brief.caller_name}. This call is being transcribed. To stop calls from us, "
                f"press 1 at any time. We called {brief.business} about {purpose}. Can you help "
                "with that now?"
            )
        else:
            self.introduction = (
                f"Hi, this is {BRAND}, an AI assistant calling for {brief.caller_name}. "
                f"This call is being transcribed. Is this {brief.business}, and could you help "
                f"with {purpose}?"
            )
        digits = callback_number[-10:]
        spoken = ", ".join(" ".join(part) for part in (digits[:3], digits[3:6], digits[6:]))
        self.phone_number = f"You can reach us at {spoken}."
        self.order = brief.order
        self.acceptance = None
        if self.order:
            task = ORDER_TASK.format(caller_name=brief.caller_name, terms=self.order.terms)
            self.acceptance = (
                f"Then {brief.caller_name} would like to go ahead with the order, for "
                f"{dollars(self.order.approved_price)} in total. Can you confirm you have it?"
            )
            self.not_yet = f"I have to check that with {brief.caller_name} first."
        else:
            task = QUOTE_TASK.format(caller_name=brief.caller_name)
        if brief.they_called:
            earlier = brief.earlier or "Nobody answered, or it was cut off."
            task = CALLBACK.format(earlier=earlier) + task
        self.caller_name = brief.caller_name
        # Kept up to date from outside, as asking nobody would only waste the business's time.
        self.customer_is_watching = False
        self.asking = False
        self.questions_left = MOST_QUESTIONS
        self.system = SYSTEM.format(
            brand=BRAND,
            today=spoken_date(datetime.now(UTC)),
            business=brief.business,
            caller_name=brief.caller_name,
            request=brief.request,
            task=task,
            rules=RULES.format(task_rule=ORDER_RULE if self.order else QUOTE_RULE),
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
        words = STILL_THERE
        if self.asking:
            words = f"I am still checking with {self.caller_name}. One moment, please."
        self._remember(words)
        await self.act(Say(words, last=True))

    def learn(self, answer: str | None) -> None:
        """Take in the customer's answer, or that none came."""
        self.asking = False
        if answer:
            news = f"{self.caller_name}, the customer, answered: {answer}\nTell the business."
        else:
            news = (
                f"{self.caller_name} did not answer in time. Say you will check with them later, "
                "and finish getting the quote for what the business can do."
            )
        self.messages.append({"role": "user", "content": [{"type": "text", "text": f"[{news}]"}]})

    async def respond(self) -> None:
        """Speak after learning something, without having been spoken to."""
        await self._think()

    async def opt_out(self) -> None:
        """They pressed 1. Written down as their words, so the review knows."""
        self.record(Line("business", "(Pressed 1 to stop calls from us.)"))
        done = "Done. We will not contact this number again."
        self._remember(done)
        await self.act(Say(done, last=True, interruptible=False))
        await self.finish()

    async def finish(self) -> None:
        if self.introduced:
            parting = self.phone_number
            if not (self.last_line and re.search(r"\bbye|goodbye", self.last_line.body, re.I)):
                parting += " Goodbye."
            self._remember(parting)
            await self.act(Say(parting, last=True, interruptible=False))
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

    def _questions(self) -> list[str]:
        """What we asked so far, one per turn, without the fixed words. Counted from what was
        heard, so interruptions do not count and a reconnected call remembers."""
        asked = []
        for message in self.messages:
            if message["role"] != "assistant":
                continue
            text = " ".join(b["text"] for b in message["content"] if b["type"] == "text")
            for fixed in (self.introduction, self.acceptance, STILL_THERE):
                text = text.replace(fixed or "", "")
            questions = re.findall(r"[^.!?]*\?", text)
            if questions:
                asked.append(" ".join(questions))
        return asked

    def _pressure(self) -> tuple[str, bool]:
        """What to tell the model about time and repeats, and if this turn is the last."""
        elapsed = time.monotonic() - self.started
        asked = self._questions()
        if elapsed > WRAP_UP_SECONDS or len(asked) >= MAX_QUESTIONS:
            return CLOSING.format(caller_name=self.caller_name), True
        notes = ""
        worn_out = [
            topic
            for topic, words in TOPICS.items()
            if sum(bool(re.search(words, q, re.IGNORECASE)) for q in asked) >= MAX_REPEATS
        ]
        if worn_out:
            notes += ASKED_ENOUGH.format(
                topics=" and ".join(worn_out), caller_name=self.caller_name
            )
        if len(asked) == MAX_QUESTIONS - 1:
            notes += LAST_QUESTION
        elif elapsed > HURRY_SECONDS:
            notes += HURRY
        return notes, False

    async def _think(self, refused: bool = False) -> None:
        """Take a turn. `refused` means that an offer was just refused in this one."""
        pressure, closing = self._pressure()
        said = ""
        calls = []
        try:
            async with self.client.messages.stream(
                model=claude.CALL_MODEL,
                max_tokens=400,
                # Thinking would be heard as silence.
                thinking={"type": "disabled"},
                output_config={"effort": "low"},
                system=self.system + pressure,
                tools=self._tools(closing),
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
            await self._use(call, refused)
            if call.name in ("accept_offer", "ask_customer"):
                return  # Hanging up now would cut off the answer.
        # Never left to the model, which could go on asking.
        if closing and not any(call.name in ("end_call", "wait") for call in calls):
            await self.finish()

    def _tools(self, closing: bool) -> list[dict]:
        if self.order:
            # Its terms are settled. Anything different needs a new approval.
            return [*TOOLS, ACCEPT_OFFER]
        time_left = WRAP_UP_SECONDS - (time.monotonic() - self.started)
        if (
            self.customer_is_watching
            and not self.asking
            and not closing
            and self.questions_left
            and time_left > QUESTION_SECONDS
        ):
            return [*TOOLS, ASK_CUSTOMER]
        return TOOLS

    def _refusal(self, call: anthropic.types.ToolUseBlock) -> str | None:
        """Why an offer cannot be accepted. Checked here, so it never depends on the model."""
        price = call.input.get("total_price")
        if not isinstance(price, int | float) or not 0 <= price <= self.order.approved_price:
            problem = f"The customer approved {dollars(self.order.approved_price)} at most."
        elif call.input.get("same_terms") is not True:
            problem = "The customer has not approved the new terms."
        else:
            return None
        return (
            f"Not accepted, and nothing was said. {problem} Make sure you have the new price, "
            "ready time and conditions, say you will ask the customer, and finish the call."
        )

    async def _use(self, call: anthropic.types.ToolUseBlock, refused: bool) -> None:
        if call.name == "end_call":
            await self.finish()
        elif call.name == "wait":
            await self.act(Wait())
        elif call.name == "ask_customer":
            question = str(call.input.get("question") or "The business needs your answer.")
            options = call.input.get("options")
            if not isinstance(options, list):
                options = []
            self.asking = True
            self.questions_left -= 1
            # Asked before it is said, because they can start talking while we say it.
            await self.act(AskCustomer(question, [str(option)[:80] for option in options[:3]]))
            hold = f"One moment, let me ask {self.caller_name}."
            self._remember(hold)
            await self.act(Say(hold, last=True))
        elif call.name == "accept_offer":
            if self._refusal(call):
                if refused:
                    self._remember(self.not_yet)
                    await self.act(Say(self.not_yet, last=True))
                    await self.finish()
                else:
                    await self._think(refused=True)
                return
            await self.act(AcceptOffer())
            self._remember(self.acceptance)
            await self.act(Say(self.acceptance, last=True, interruptible=False))
        else:
            digits = re.sub(r"[^0-9*#]", "", str(call.input.get("digits", "")))
            if digits:
                await self.act(PressKeys(digits))

    def _result(self, call: anthropic.types.ToolUseBlock) -> str:
        if call.name == "ask_customer":
            return "Asked. Until the answer comes, settle nothing with the business."
        if call.name != "accept_offer":
            return "Done."
        # If they start talking first, the words are never said and it has to be called again.
        return self._refusal(call) or "Allowed. The order is placed once you have said so."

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
                {"type": "tool_result", "tool_use_id": call.id, "content": self._result(call)}
                for call in calls
            ]
            self.messages.append({"role": "user", "content": results})
