"""The live call card inside Claude: its page, and the tools that only the page calls.

The page is an MCP App. Claude shows it beside a tool's result, in a sandbox that can reach
nothing but this server's tools. It asks `watch_request` for news every two seconds during a
call, and less often between calls, so retries and shops that call back show up by themselves.
"""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastmcp.apps import AppConfig
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field
from twilio.base.exceptions import TwilioException

from offline_commerce import database
from offline_commerce.agent import phone, results, store
from offline_commerce.agent.tools import (
    CARD,
    OrderStarted,
    Planned,
    Quote,
    Said,
    finish_stuck,
    place_order,
    still_to_come,
    tools,
    with_shown_names,
)

log = logging.getLogger(__name__)
PAGE = (Path(__file__).parent / "card.html").read_text()

# Saying that someone is watching this often is enough. See store.WATCHING_SECONDS.
WATCH_EVERY = timedelta(seconds=5)
# close_stale_contacts gives up on a call after this long.
STALE_AFTER = timedelta(minutes=6)
OPEN = ("queued", "active")

ONLY_THE_CARD = AppConfig(visibility=["app"])
READS = {"readOnlyHint": True, "openWorldHint": False}
ACTS = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}


class Question(BaseModel):
    question_id: UUID
    body: str
    options: list[str]


class LiveCall(BaseModel):
    contact_id: UUID
    called_at: datetime
    they_called: bool
    is_retry: bool
    is_replaced: bool = Field(description="True when a later call says more")
    business: str
    is_rehearsal: bool
    status: str
    outcome: str | None
    summary: str | None
    seconds: int | None = Field(description="Since the first words, while the call is live")
    lines: list[Said]
    question: Question | None
    quote: Quote | None
    can_order: bool
    approved_price: float | None = Field(description="Set when this call places an order")
    confirmation: str | None
    order_cancelled: bool
    ready_now: str | None = Field(description="When a placed order is ready, after later calls")
    order_changed: bool = Field(description="True when a later call changed this order")
    follow_up: str | None = Field(description="change, cancel or check, on a call about an order")
    next_step: str | None


class LiveRequest(BaseModel):
    item: str
    suggestion: str | None = Field(description="Which offer fits best, when there are several")
    calls: list[LiveCall]
    planned: list[Planned]
    is_over: bool = Field(description="True when no later call can change anything")


@tools.resource(
    CARD,
    name="Live call card",
    description="Shows calls as they happen",
    app=AppConfig(prefers_border=True),
)
def page() -> str:
    return PAGE


@tools.tool(app=ONLY_THE_CARD, annotations=READS)
async def watch_request(request_id: UUID, on_screen: bool = True) -> LiveRequest:
    """For the live call card: everything it shows about a request, as of now.

    `on_screen` is false while the person has the page open but looks at something else.
    """
    request = await fetch(request_id)
    calls = request["contacts"]
    now = datetime.now(UTC)
    if any(c["status"] in OPEN and at(c["created_at"]) < now - STALE_AFTER for c in calls):
        await store.request("POST", "/rpc/close_stale_contacts")
        request = await fetch(request_id)
    elif await finish_stuck(calls):
        request = await fetch(request_id)
    # Also between calls, so the agent knows it can ask from the start when a shop calls back.
    seen = request["watched_at"]
    if on_screen and (seen is None or at(seen) < now - WATCH_EVERY):
        await store.request(
            "PATCH",
            "/requests",
            params={"id": f"eq.{request_id}"},
            json={"watched_at": store.now()},
        )
    calls = request["contacts"]
    planned, steps = still_to_come(request)
    ordering = any(plan.is_order for plan in planned)
    retries = {p["contact_id"] for p in request["planned_calls"] if p["retry_of"]}
    comparison = results.compare(request, calls)
    return LiveRequest(
        item=request["item"],
        suggestion=comparison.suggestion if comparison and len(comparison.offers) > 1 else None,
        calls=[
            describe(call, calls, step, ordering=ordering, is_retry=call["id"] in retries)
            for call, step in zip(calls, steps, strict=True)
        ],
        planned=planned,
        is_over=not planned
        and all(c["status"] == "finished" for c in calls)
        and any(c["outcome"] in ("ordered", "unclear") for c in calls)
        # A shop that missed a call about its order can still call back.
        and not (calls[-1]["follow_up"] and calls[-1]["outcome"] in ("voicemail", "no_answer")),
    )


def at(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp)


async def fetch(request_id: UUID) -> dict:
    # With the user's own token, so nobody can watch another person's calls.
    rows = await database.request(
        "GET",
        "/requests",
        params={
            "id": f"eq.{request_id}",
            "select": (
                "item,needed_by,budget,watched_at,contacts(id,business_id,business_name,is_rehearsal,status,outcome,summary,"
                "created_at,ended_at,callback_of,"
                "quotes(quote_id:contact_id,price,price_details,ready_by,conditions,"
                "deposit,meets_deadline,open_questions,created_at,"
                "offered_instead,customer_steps),"
                "order:orders(approved_price,confirmation,cancelled_at),"
                "follow_up:follow_ups(kind,message,has_order,ready_by,customer_steps),"
                "messages(speaker,body,created_at),"
                "questions(question_id:id,body,options,answer,closed_at)),"
                "planned_calls(business_name,is_rehearsal,call_at,retry_of,quote_id,closed_at,"
                "contact_id)"
            ),
            "contacts.order": "created_at,id",
            "contacts.messages.order": "created_at",
            "contacts.questions.order": "created_at",
            "planned_calls.order": "call_at",
        },
    )
    if not rows:
        raise ToolError("No such request.")
    return with_shown_names(rows[0])


def describe(
    call: dict, calls: list[dict], next_step: str | None, *, ordering: bool, is_retry: bool
) -> LiveCall:
    live = call["status"] == "active"
    lines = call["messages"]
    order = call["order"] or {}
    waiting = [q for q in call["questions"] if not q["closed_at"] and q["answer"] is None]
    orderable = not ordering and can_order(call, calls)
    return LiveCall(
        contact_id=call["id"],
        called_at=call["created_at"],
        they_called=call["callback_of"] is not None,
        is_retry=is_retry,
        is_replaced=call["status"] == "finished" and next_step is None and not orderable,
        business=call["business_name"],
        seconds=(
            max(0, int((datetime.now(UTC) - at(lines[0]["created_at"])).total_seconds()))
            if live and lines
            else None
        ),
        lines=lines,
        question=waiting[0] if live and waiting else None,
        quote=call["quotes"] and {**call["quotes"], "expires_at": results.expiry(call["quotes"])},
        can_order=orderable,
        approved_price=order.get("approved_price"),
        confirmation=order.get("confirmation"),
        order_cancelled=bool(order.get("cancelled_at")),
        ready_now=results.ready_now(call, calls) if call["order"] else None,
        order_changed=bool(call["order"]) and results.is_changed(call, calls),
        follow_up=call["follow_up"] and call["follow_up"]["kind"],
        next_step=next_step,
        **{key: call[key] for key in ("is_rehearsal", "status", "outcome", "summary")},
    )


def can_order(call: dict, calls: list[dict]) -> bool:
    """Whether to offer the quote of this call. `open_order` has the last word."""
    if not call["quotes"] or call["outcome"] not in ("quoted", "changed"):
        return False
    if results.expired(call["quotes"]):
        return False
    if any(c["order"] and c["status"] != "finished" for c in calls):
        return False
    if any(c["outcome"] in ("ordered", "unclear") for c in calls):
        return False
    # A later call to the same shop can replace or withdraw this offer.
    later = calls[calls.index(call) + 1 :]
    return not any(
        results.business_of(c) == results.business_of(call)
        and c["outcome"] in ("quoted", "changed", "unavailable", "declined")
        for c in later
    )


@tools.tool(app=ONLY_THE_CARD, annotations=ACTS)
async def hang_up_call(contact_id: UUID) -> str:
    """For the live call card: end one call. What the business already said is kept."""
    rows = await database.request(
        "GET", "/contacts", params={"id": f"eq.{contact_id}", "select": "status,twilio_sid"}
    )
    if not rows:
        raise ToolError("No such call.")
    [call] = rows
    if call["status"] not in OPEN:
        return "The call is already over."
    # A call that is still ringing has nothing to review.
    await store.update_contact(
        str(contact_id),
        only_if=["queued"],
        status="finished",
        outcome="cancelled",
        ended_at=store.now(),
    )
    if call["twilio_sid"]:
        try:
            await phone.hang_up(call["twilio_sid"])
        except (TwilioException, OSError, TimeoutError) as error:
            log.exception("Could not hang up call %s", call["twilio_sid"])
            raise ToolError("Could not hang up. Try again.") from error
    return "Hanging up."


@tools.tool(app=ONLY_THE_CARD, annotations=ACTS)
async def answer_question(
    question_id: UUID, answer: Annotated[str, Field(min_length=1, max_length=300)]
) -> str:
    """For the live call card: the user's answer to what the agent asked during a call."""
    mine = await database.request(
        "GET", "/questions", params={"id": f"eq.{question_id}", "select": "id"}
    )
    if not mine:
        raise ToolError("No such question.")
    if not answer.strip():
        raise ToolError("Write an answer first.")
    if not await store.answer_question(str(question_id), answer.strip()):
        raise ToolError("The call has moved on, so this answer was not used.")
    return "Sent."


@tools.tool(app=ONLY_THE_CARD, annotations=ACTS)
async def approve_order(
    quote_id: UUID,
    approved_price: Annotated[float, Field(ge=0, le=100_000)],
    share_phone: bool = False,
) -> OrderStarted:
    """For the live call card: the user pressed the button that approves this exact quote."""
    number = None
    if share_phone:
        [profile] = await database.request(
            "GET", "/profiles", params={"id": f"eq.{database.user_id()}", "select": "phone"}
        )
        number = profile["phone"]
    return await place_order(quote_id, approved_price, number)
