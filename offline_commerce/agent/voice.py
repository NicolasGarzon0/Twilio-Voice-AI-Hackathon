"""Phone calls: Twilio's webhooks, and the live conversation over its websocket.

Twilio turns speech into text and text into speech (ConversationRelay). This side
decides what to say and when.
"""

import asyncio
import json
import logging
import time
from collections.abc import Coroutine
from dataclasses import replace

import httpx
from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect
from starlette.datastructures import FormData
from twilio.base.exceptions import TwilioException
from twilio.twiml.voice_response import Connect, Gather, VoiceResponse

from offline_commerce.agent import phone, review, store
from offline_commerce.agent.brief import BRAND, Brief
from offline_commerce.agent.conversation import (
    AcceptOffer,
    Action,
    AskCustomer,
    CallAgent,
    HangUp,
    PressKeys,
    Say,
    Wait,
)
from offline_commerce.agent.store import Line, now
from offline_commerce.config import settings

log = logging.getLogger(__name__)
router = APIRouter()

# How long to stay quiet, in seconds, before acting on silence.
FIRST_WORDS = 4
PATIENCE = 10
MENU_PATIENCE = 20
HOLD_PATIENCE = 90
# How long the business waits while the customer answers on the live call card.
ANSWER_SECONDS = 40
ANSWER_PATIENCE = 18
# A gap this long means the business is not in the middle of a sentence.
PAUSE = 1
LONGEST_PAUSE_WAIT = 8
# How often to check whether the customer has that card open.
WATCH_SECONDS = 8
# Twilio does not say when it finished speaking, so this estimates it.
CHARACTERS_PER_SECOND = 14

# Words the speech recognition got wrong on real calls, or is likely to.
HINTS = ("Zelle", "Venmo", "Cash App", "PayPal", "Apple Pay", "deposit", "half up front")

NOT_CONNECTED = {"busy": "no_answer", "no-answer": "no_answer", "failed": "failed"}


def twiml(response: VoiceResponse) -> Response:
    return Response(str(response), media_type="text/xml")


def hang_up() -> Response:
    response = VoiceResponse()
    response.hangup()
    return twiml(response)


@router.post("/twilio/voice/answer")
async def answer(request: Request, contact: str) -> Response:
    """Someone picked up: hand the call to the websocket."""
    await phone.signed_form(request)
    row = await store.get_contact(id=contact)
    if row is None or row["status"] == "finished":
        return hang_up()
    return converse(row)


def converse(row: dict) -> Response:
    """Connect a call to the agent."""
    they_called = bool(row["callback_of"])
    response = VoiceResponse()
    # Twilio reports the end of calls we place. For others this is a second way to hear of it.
    ended = {"contact": row["id"]} if they_called else {}
    connect = Connect(action=phone.webhook("/twilio/voice/relay-ended", **ended))
    relay = connect.conversation_relay(
        url=phone.webhook("/twilio/relay").replace("http", "ws", 1),
        hints=",".join([row["business_name"].replace(",", " "), *HINTS]),
        turn_detection=True,
        # Longest wait, in milliseconds, when it is unsure they finished. 2000 felt slow.
        speechTimeout=1500,
        # Keep words as spoken where it can. "Half" still arrives as 0.5 at times.
        deepgram_smart_format=False,
        # Unfinished speech shows that a long recording is still talking.
        partial_prompts=True,
        ignore_backchannel=True,
        application_reconnect=True,
        # They can press 1 to opt out.
        dtmf_detection=they_called,
    )
    relay.parameter(name="contact", value=row["id"])
    response.append(connect)
    return twiml(response)


@router.post("/twilio/voice/relay-ended")
async def relay_ended(request: Request, contact: str | None = None) -> Response:
    form = await phone.signed_form(request)
    if form.get("ErrorCode"):
        log.error("ConversationRelay %s: %s", form["ErrorCode"], form.get("ErrorMessage"))
    if contact and (row := await store.get_contact(id=contact)):
        # Only noted, as the caller waits for this answer. The review follows with the status,
        # or when the person checks their request.
        await mark_ended(row, "completed")
    return hang_up()


@router.post("/twilio/voice/status")
async def status(request: Request, contact: str) -> Response:
    """The call is over, or never connected."""
    form = await phone.signed_form(request)
    row = await store.get_contact(id=contact)
    ending = form.get("CallStatus")
    if row and ending in (*NOT_CONNECTED, "canceled", "completed"):
        if await mark_ended(row, ending) or row["status"] == "reviewing":
            await review.finish(contact)
    return Response(status_code=204)


async def mark_ended(row: dict, ending: str) -> bool:
    """Hand a call over to the review, unless that was done before."""
    changes = {}
    if ending == "canceled":
        changes["outcome"] = "cancelled"
    elif ending != "completed":
        changes["outcome"] = NOT_CONNECTED[ending]
    elif row["status"] == "queued" and not row["outcome"]:
        # Answered, but the conversation never started.
        changes["outcome"] = "failed"
    if "outcome" in changes:
        changes["transcript_complete"] = True
    return await store.update_contact(
        row["id"], only_if=["queued", "active"], status="reviewing", ended_at=now(), **changes
    )


@router.post("/twilio/voice/machine")
async def machine(request: Request, contact: str) -> Response:
    """Twilio's guess at who answered. Only certain signs count, as phone menus look alike."""
    form = await phone.signed_form(request)
    if form.get("AnsweredBy") in ("machine_end_beep", "fax") and await store.update_contact(
        contact, only_if=["queued", "active"], outcome="voicemail"
    ):
        try:
            await phone.hang_up(form["CallSid"])
        except TwilioException:
            log.exception("Could not hang up on voicemail")
    return Response(status_code=204)


@router.post("/twilio/voice/inbound")
async def inbound(request: Request) -> Response:
    """A business calls back the number it saw. If there is something to finish, the agent does."""
    form = await phone.signed_form(request)
    response = VoiceResponse()
    if "Digits" not in form and (contact := await callback(form)):
        return converse(contact)
    if form.get("Digits") == "1":
        await store.remember_number(form["From"], blocked_at=now())
        response.say("Done. We will not contact this number again. Goodbye.")
    else:
        menu = Gather(num_digits=1, action=phone.webhook("/twilio/voice/inbound"))
        menu.say(
            f"Hello, this is {BRAND}. We are an AI assistant that calls local businesses to get "
            "quotes and place orders for customers. To stop calls from us, press 1. Otherwise, "
            "there is nothing you need to do."
        )
        response.append(menu)
        response.say("Thank you. Goodbye.")
    return twiml(response)


async def callback(form: FormData) -> dict | None:
    """The contact opened for a business that calls back, if our last call left one to finish."""
    contact_id = await store.request(
        "POST", "/rpc/open_callback", json={"from_number": form.get("From", "")}
    )
    if not contact_id:
        return None
    await store.update_contact(contact_id, twilio_sid=form["CallSid"])
    try:
        await phone.follow_call(form["CallSid"], contact_id)
    except (TwilioException, OSError, TimeoutError):
        # The agent watches the time as well, so the call can go on.
        log.exception("Could not follow a call that came in")
    return await store.get_contact(id=contact_id)


@router.websocket("/twilio/relay")
async def relay(websocket: WebSocket) -> None:
    if not phone.is_signed_websocket(websocket):
        await websocket.close(1008)
        return
    await websocket.accept()
    setup = json.loads(await websocket.receive_text())
    contact = await store.get_contact(id=setup["customParameters"]["contact"])
    # Refused when the person cancelled while the phone was ringing.
    if contact is None or not await store.update_contact(
        contact["id"], only_if=["queued", "active"], status="active", transcript_complete=False
    ):
        await websocket.send_json({"type": "end"})
        return
    await Call(websocket, contact, await store.get_lines(contact["id"])).run()


class Call:
    """One live call: hears Twilio's events, and speaks for the agent."""

    def __init__(self, websocket: WebSocket, contact: dict, so_far: list[Line]) -> None:
        self.websocket = websocket
        self.contact_id = contact["id"]
        self.number = contact["to_number"]
        self.is_rehearsal = contact["is_rehearsal"]
        self.they_called = bool(contact["callback_of"])
        self.request_id = contact["request_id"]
        self.unsaved: asyncio.Queue[Line | None] = asyncio.Queue()
        self.agent = CallAgent(
            Brief.of(contact),
            callback_number=settings.twilio_phone_number,
            act=self.act,
            # A copy, because an interruption rewrites the line.
            record=lambda line: self.unsaved.put_nowait(replace(line)),
            so_far=so_far,
        )
        self.turn: asyncio.Task | None = None
        self.question: asyncio.Task | None = None
        self.mid_speech = False
        self.ending = False
        self.checked_in = False
        self.patience = FIRST_WORDS
        self.last_heard = self.speaking_until = time.monotonic()

    async def run(self) -> None:
        writer = asyncio.create_task(self.save_lines())
        silence = asyncio.create_task(self.watch_silence())
        if self.they_called and not self.agent.introduced:
            self.start_turn(self.agent.introduce())
        customer = asyncio.create_task(self.watch_customer())
        try:
            async for message in self.websocket.iter_text():
                await self.handle(json.loads(message))
        except (WebSocketDisconnect, RuntimeError):
            pass  # They hung up. The transcript below still matters.
        finally:
            silence.cancel()
            customer.cancel()
            if self.question:
                self.question.cancel()
                await asyncio.wait({self.question})
            await self.stop_turn(hung_up=True)
            self.unsaved.put_nowait(None)
            await writer
            await store.update_contact(self.contact_id, transcript_complete=True)

    async def handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "error":
            log.error("ConversationRelay: %s", event.get("description"))
        if self.ending:
            return
        if kind == "interrupt":
            await self.stop_turn()
            self.speaking_until = time.monotonic()
            self.agent.interrupted(event.get("utteranceUntilInterrupt", ""))
        elif kind == "dtmf" and event.get("digit") == "1" and self.they_called:
            await self.stop_turn()
            # In a rehearsal the number is ours, and blocking it would end the testing.
            if not self.is_rehearsal:
                await store.remember_number(self.number, blocked_at=now())
            self.start_turn(self.agent.opt_out())
        elif kind == "prompt":
            self.last_heard = time.monotonic()
            words = event.get("voicePrompt", "").strip()
            if event.get("last", True) and words:
                await self.stop_turn()
                self.checked_in = False
                self.start_turn(self.agent.hear(words))

    def start_turn(self, work: Coroutine) -> None:
        self.turn = asyncio.create_task(self.take_turn(work))

    async def take_turn(self, work: Coroutine) -> None:
        try:
            await work
        except (WebSocketDisconnect, RuntimeError):
            pass  # They hung up while we were speaking.
        except Exception:
            log.exception("A turn failed")

    async def stop_turn(self, hung_up: bool = False) -> None:
        if self.turn and not self.turn.done():
            self.turn.cancel()
            await asyncio.wait({self.turn})
        if self.mid_speech and not hung_up:
            await self.act(Say("", last=True))

    async def act(self, action: Action) -> None:
        match action:
            case Say(text, last, interruptible):
                self.mid_speech = not last
                self.patience = ANSWER_PATIENCE if self.agent.asking else PATIENCE
                started = max(self.speaking_until, time.monotonic())
                self.speaking_until = started + len(text) / CHARACTERS_PER_SECOND
                await self.websocket.send_json(
                    {"type": "text", "token": text, "last": last, "interruptible": interruptible}
                )
            case PressKeys(digits):
                self.last_heard = time.monotonic()
                self.patience = MENU_PATIENCE
                await self.websocket.send_json({"type": "sendDigits", "digits": digits})
            case Wait():
                self.patience = HOLD_PATIENCE
            case AskCustomer(question, options):
                self.question = asyncio.create_task(self.ask_customer(question, options))
            case AcceptOffer():
                # Saved before it is said, so a dropped call never hides a possible order.
                await store.update_order(self.contact_id, accepted_at=now())
            case HangUp():
                self.ending = True
                await asyncio.sleep(max(0, self.speaking_until - time.monotonic()))
                await self.websocket.send_json({"type": "end"})

    async def watch_silence(self) -> None:
        while not self.ending:
            if self.turn and not self.turn.done():
                await asyncio.wait({self.turn})
                continue
            quiet_since = max(self.last_heard, self.speaking_until)
            left = quiet_since + self.patience - time.monotonic()
            if left > 0:
                # Briefly, as the patience can change meanwhile.
                await asyncio.sleep(min(left, 1))
            elif not self.agent.introduced:
                self.start_turn(self.agent.introduce())
            elif self.agent.asking and self.checked_in:
                await asyncio.sleep(1)  # The answer, or giving up on it, comes next.
            elif not self.checked_in:
                self.checked_in = True
                self.start_turn(self.agent.check_in())
            else:
                self.start_turn(self.agent.finish())

    async def watch_customer(self) -> None:
        """Keep track of whether the customer could answer a question."""
        while not self.ending:
            try:
                self.agent.customer_is_watching = await store.is_watched(self.request_id)
            except httpx.HTTPError:
                self.agent.customer_is_watching = False
            await asyncio.sleep(WATCH_SECONDS)

    async def ask_customer(self, question: str, options: list[str]) -> None:
        answer = None
        try:
            answer = await store.ask_customer(self.contact_id, question, options, ANSWER_SECONDS)
        except Exception:
            log.exception("Could not ask the customer of contact %s", self.contact_id)
        await self.wait_for_a_pause()
        if self.ending:
            return
        self.checked_in = False
        self.agent.learn(answer)
        self.start_turn(self.agent.respond())

    async def wait_for_a_pause(self) -> None:
        """Return once nobody is talking. A noisy line is not waited for forever."""
        give_up = time.monotonic() + LONGEST_PAUSE_WAIT
        while True:
            now = time.monotonic()
            if self.turn and not self.turn.done():
                await asyncio.wait({self.turn})
            elif now < self.speaking_until:
                await asyncio.sleep(self.speaking_until - now)
            elif now < min(self.last_heard + PAUSE, give_up):
                await asyncio.sleep(0.1)
            else:
                return

    async def save_lines(self) -> None:
        while line := await self.unsaved.get():
            try:
                await store.save_line(self.contact_id, line)
            except httpx.HTTPError:
                log.exception("Could not save a line of contact %s", self.contact_id)
