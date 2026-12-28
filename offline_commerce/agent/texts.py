"""Text messages: the first one we send, and answers to what comes back."""

import logging

import anthropic
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, ValidationError
from twilio.base.exceptions import TwilioException
from twilio.twiml.messaging_response import MessagingResponse

from offline_commerce.agent import claude, phone, review, store
from offline_commerce.agent.brief import BRAND, RULES, Brief
from offline_commerce.agent.store import Line, now

log = logging.getLogger(__name__)
router = APIRouter()

MAX_AGENT_TEXTS = 6
STOP_WORDS = {"stop", "stopall", "unsubscribe", "end", "quit", "cancel", "revoke", "optout"}

SYSTEM = """\
You are an AI assistant from {brand}, texting with {business} for a customer named
{caller_name}.

<request>
{request}
</request>

Find out whether they can do this, the total price, when it would be ready, and any
conditions such as a deposit. Ask for everything still missing in one short, plain text of
under 300 characters. Once you have the answer, or cannot get one, thank them and set
finished to true.

{rules}"""


class Reply(BaseModel):
    text: str
    finished: bool = Field(description="True when no further reply from them is needed")


SORRY = Reply(text="Thank you. We will pass this on to the customer.", finished=True)


def first_text(brief: Brief) -> str:
    """Fixed words, so who we are and how to opt out never depend on a model."""
    needed_by = f" Needed by: {brief.needed_by}." if brief.needed_by else ""
    details = f" Details: {brief.details[:300]}." if brief.details else ""
    return (
        f"Hi, this is {BRAND}, an AI assistant texting {brief.business} for "
        f"{brief.caller_name}. Request: {brief.item}.{needed_by}{details} "
        "Can you do this, what would it cost, and when would it be ready? "
        "Reply STOP to opt out."
    )


async def send(contact: dict, body: str) -> None:
    sid = await phone.send_text(contact["id"], contact["to_number"], body)
    await store.save_line(contact["id"], Line("agent", body), sid)


@router.post("/twilio/text")
async def inbound(request: Request) -> Response:
    """A text arrived on our number."""
    form = await phone.signed_form(request)
    # Replies go out through the API, which reports a failure to send.
    done = Response(str(MessagingResponse()), media_type="text/xml")
    sender, body = form["From"], form.get("Body", "").strip()
    keyword = form.get("OptOutType", "").upper()
    contact = await store.get_contact(to_number=sender, channel="text")
    is_open = contact is not None and contact["status"] in ("queued", "active")

    if keyword == "STOP" or body.lower().strip(".! ") in STOP_WORDS:
        await store.remember_number(sender, blocked_at=now(), text_allowed_at=None)
        if is_open:
            await store.save_line(contact["id"], Line("business", body), form["MessageSid"])
            await store.update_contact(
                contact["id"],
                only_if=["queued", "active"],
                status="finished",
                outcome="declined",
                ended_at=now(),
            )
        return done
    if keyword == "START":
        await store.remember_number(sender, blocked_at=None)
    if keyword or not is_open or not body:
        return done
    if not await store.save_line(contact["id"], Line("business", body), form["MessageSid"]):
        return done

    await store.update_contact(contact["id"], only_if=["queued"], status="active")
    lines = await store.get_lines(contact["id"])
    reply = await write_reply(Brief.of(contact), lines)
    if sum(line.speaker == "agent" for line in lines) >= MAX_AGENT_TEXTS - 1:
        reply = SORRY
    try:
        await send(contact, reply.text)
    except TwilioException:
        log.exception("Could not send a text")
    if reply.finished and await store.update_contact(
        contact["id"],
        only_if=["queued", "active"],
        status="reviewing",
        ended_at=now(),
        transcript_complete=True,
    ):
        await review.finish(contact["id"])
    return done


@router.post("/twilio/text/status")
async def status(request: Request, contact: str) -> Response:
    """Twilio reports whether a text got through. Landlines and blocked senders fail here."""
    form = await phone.signed_form(request)
    if form.get("MessageStatus") in ("failed", "undelivered"):
        log.error("Text not delivered: %s", form.get("ErrorCode"))
        await store.update_contact(
            contact,
            only_if=["queued"],
            status="finished",
            outcome="failed",
            summary="The text could not be delivered.",
            ended_at=now(),
        )
    return Response(status_code=204)


async def write_reply(brief: Brief, lines: list[Line]) -> Reply:
    # The API wants the other side to go first, and we did.
    messages = [{"role": "user", "content": "(Start the conversation.)"}]
    for line in lines:
        role = "assistant" if line.speaker == "agent" else "user"
        messages.append({"role": role, "content": line.body})
    try:
        # Twilio stops waiting for this webhook after 15 seconds.
        message = await claude.client(timeout=12, max_retries=0).beta.messages.parse(
            model=claude.TEXT_MODEL,
            max_tokens=2000,
            output_config={"effort": "low"},
            system=SYSTEM.format(
                brand=BRAND,
                business=brief.business,
                caller_name=brief.caller_name,
                request=brief.request,
                rules=RULES,
            ),
            output_format=Reply,
            messages=messages,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except (anthropic.APIError, ValidationError, ValueError):
        log.exception("Claude failed to answer a text")
        return SORRY
    if message.stop_reason != "end_turn" or message.parsed_output is None:
        log.error("A text reply stopped with %s", message.stop_reason)
        return SORRY
    return message.parsed_output
