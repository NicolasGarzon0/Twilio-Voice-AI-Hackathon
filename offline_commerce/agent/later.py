"""Calls that happen later: one retry after a missed call, and calls that wait for opening hours.

The database keeps the time. Every minute it checks for due calls, and posts here if there are any.
"""

import logging

from fastapi import APIRouter, Response

from offline_commerce.agent import store
from offline_commerce.agent.tools import dial
from offline_commerce.config import settings

log = logging.getLogger(__name__)
router = APIRouter()


@router.post("/calls/due")
async def make_due_calls() -> Response:
    """Make the calls whose time has come. Open to anyone, because it can only do what is due."""
    due = await store.request(
        "GET",
        "/planned_calls",
        params={
            "select": "id,to_number,is_rehearsal",
            "closed_at": "is.null",
            "call_at": f"lte.{store.now()}",
            "order": "call_at",
            "limit": 20,
        },
    )
    # One at a time, as several can be for the same number.
    for plan in due:
        if not plan["is_rehearsal"] and not settings.contact_real_businesses:
            await store.close_planned(
                {"id": f"eq.{plan['id']}"}, refusal="Contacting real businesses is turned off."
            )
            continue
        refusal = await dial(
            plan["to_number"], plan["is_rehearsal"], "start_planned_call", plan_id=plan["id"]
        )
        if refusal:
            log.info("Planned call %s was not made: %s", plan["id"], refusal)
    return Response(status_code=204)
