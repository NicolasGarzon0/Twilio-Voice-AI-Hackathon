"""Database access for the agent.

Twilio's requests arrive with no signed in user, so these use the secret key, which
bypasses row level security. Anything a person asks for goes through
`offline_commerce.database` instead.
"""

import asyncio
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4

import httpx

from offline_commerce.config import settings


def now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class Line:
    """One thing said on a call."""

    speaker: Literal["agent", "business"]
    body: str
    id: str = field(default_factory=lambda: str(uuid4()))
    created_at: str = field(default_factory=now)


async def request(method: str, path: str, *, prefer: str = "", **kwargs: Any) -> list[dict]:
    async with httpx.AsyncClient(base_url=f"{settings.supabase_url}/rest/v1", timeout=10) as client:
        response = await client.request(
            method,
            path,
            headers={
                "apikey": settings.supabase_secret_key.get_secret_value(),
                "Prefer": f"return=representation,{prefer}",
            },
            **kwargs,
        )
    response.raise_for_status()
    return response.json() if response.content else []


async def get_contact(**match: str) -> dict | None:
    """The newest matching contact, with its request, and its order if it places one."""
    rows = await request(
        "GET",
        "/contacts",
        params={
            "select": (
                "*,requests(caller_name,item,details,needed_by,budget,left_open),"
                "orders(approved_price,customer_phone,accepted_at,"
                "quotes(price_details,ready_by,conditions))"
            ),
            "order": "created_at.desc",
            "limit": 1,
            **{column: f"eq.{value}" for column, value in match.items()},
        },
    )
    if not rows:
        return None
    [contact] = rows
    if contact["callback_of"]:
        # What a business already told us, for when it calls back.
        [earlier] = await request(
            "GET",
            "/contacts",
            params={"id": f"eq.{contact['callback_of']}", "select": "summary"},
        )
        contact["earlier"] = earlier["summary"]
    return contact


async def update_contact(contact_id: str, *, only_if: Iterable[str] = (), **changes: Any) -> bool:
    """Change a contact, optionally only while it has one of these statuses."""
    params = {"id": f"eq.{contact_id}"}
    if only_if:
        params["status"] = f"in.({','.join(only_if)})"
    return bool(await request("PATCH", "/contacts", params=params, json=changes))


async def close_planned(match: dict[str, str], **changes: Any) -> int:
    """Close the calls that still wait for their time, and say how many."""
    params = {**match, "closed_at": "is.null"}
    changes["closed_at"] = now()
    return len(await request("PATCH", "/planned_calls", params=params, json=changes))


async def update_order(contact_id: str, **changes: Any) -> None:
    await request("PATCH", "/orders", params={"contact_id": f"eq.{contact_id}"}, json=changes)


async def get_lines(contact_id: str) -> list[Line]:
    rows = await request(
        "GET",
        "/messages",
        params={
            "contact_id": f"eq.{contact_id}",
            "select": "speaker,body,id,created_at",
            "order": "created_at",
        },
    )
    return [Line(**row) for row in rows]


async def save_line(contact_id: str, line: Line) -> None:
    """Save a line, or its new wording."""
    await request(
        "POST",
        "/messages",
        params={"on_conflict": "id"},
        prefer="resolution=merge-duplicates",
        json={**asdict(line), "contact_id": contact_id},
    )


async def remember_number(number: str, **facts: Any) -> None:
    await request(
        "POST",
        "/phone_numbers",
        params={"on_conflict": "number"},
        prefer="resolution=merge-duplicates",
        json={"number": number, **facts},
    )


# The card says it is on screen every five seconds or so, and every fifteen when little happens.
WATCHING_SECONDS = 25


def is_recent(watched_at: str | None) -> bool:
    """Whether the live call card was on screen a moment ago."""
    since = datetime.now(UTC) - timedelta(seconds=WATCHING_SECONDS)
    return watched_at is not None and datetime.fromisoformat(watched_at) > since


async def is_watched(request_id: str) -> bool:
    """Whether the person has the live call card open right now."""
    rows = await request(
        "GET", "/requests", params={"id": f"eq.{request_id}", "select": "watched_at"}
    )
    return bool(rows) and is_recent(rows[0]["watched_at"])


async def ask_customer(
    contact_id: str, body: str, options: list[str], seconds: float
) -> str | None:
    """Show a question on the card. Returns the answer, or None if none came in time."""
    [question] = await request(
        "POST", "/questions", json={"contact_id": contact_id, "body": body, "options": options}
    )
    this = {"id": f"eq.{question['id']}"}
    deadline = time.monotonic() + seconds
    try:
        while question["answer"] is None and time.monotonic() < deadline:
            await asyncio.sleep(1)
            [question] = await request("GET", "/questions", params=this)
    finally:
        # Also when the call ends. The row comes back, so an answer that landed at the last
        # moment still counts.
        [question] = await request("PATCH", "/questions", params=this, json={"closed_at": now()})
    return question["answer"]


async def answer_question(question_id: str, answer: str) -> bool:
    """Save the person's answer, unless there is one or the agent stopped waiting."""
    return bool(
        await request(
            "PATCH",
            "/questions",
            params={"id": f"eq.{question_id}", "answer": "is.null", "closed_at": "is.null"},
            json={"answer": answer},
        )
    )
