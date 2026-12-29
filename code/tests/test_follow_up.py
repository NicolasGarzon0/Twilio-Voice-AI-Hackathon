"""Calls about an order that was already placed."""

import pytest
from fastmcp.exceptions import ToolError
from test_agent import (  # noqa: F401
    ORDERED,
    VENDOR,
    accept,
    ask_another,
    claude,
    contact_of,
    listen,
    mcp,
    on_the_phone,
    order,
    post,
    quoted,
    results,
    say,
    shops,
    twilio,
)

from offline_commerce.config import settings

SETTLED = {
    "outcome": "settled",
    "summary": "They moved it to Saturday at 10.",
    "has_order": True,
    "ready_by": "Saturday at 10 AM",
    "customer_steps": [],
    "do_not_contact": False,
}


async def ordered(client, twilio, claude, shop, **review):
    request, [contact] = await quoted(client, twilio, claude, shop)
    await order(client, contact)
    call = twilio.sent("Calls")[-1]
    async with on_the_phone(contact_of(call)) as line:
        await say(line, "Hello.")
        await listen(line)
        claude.script = [accept()]
        await say(line, "Still forty.")
        await listen(line)
    claude.script = [{**ORDERED, **review}]
    await post(call["StatusCallback"], CallStatus="completed")
    return request


async def follow_up(client, request, kind, message=None):
    arguments = {"request_id": request["request_id"], "kind": kind, "message": message}
    return (await client.call_tool("follow_up_order", arguments)).structured_content


async def answer(twilio, claude, **review):
    """Take the latest call as the shop, and return what the agent was told."""
    call = twilio.sent("Calls")[-1]
    async with on_the_phone(contact_of(call)) as line:
        await say(line, "Hello, Vendor.")
        assert "about the order for a tuned xylophone" in await listen(line)
        claude.script = ["Can you do that?"]
        await say(line, "Go ahead.")
        await listen(line)
        told = claude.requests[-1]["system"]
    claude.script = [{**SETTLED, **review}]
    await post(call["StatusCallback"], CallStatus="completed")
    return told


async def test_an_order_is_changed_then_cancelled(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        request = await ordered(client, twilio, claude, shops["Vendor"])
        with pytest.raises(ToolError, match="Nothing was ordered"):
            await follow_up(stranger, request, "cancel")
        with pytest.raises(ToolError, match="what to change"):
            await follow_up(client, request, "change", " ")

        started = await follow_up(client, request, "change", "Pick up Saturday at 10")
        assert started["business"] == "Vendor (demo)"
        assert twilio.sent("Calls")[-1]["To"] == VENDOR
        with pytest.raises(ToolError, match="still going on"):
            await follow_up(client, request, "check")
        told = await answer(twilio, claude)
        assert "wants to change: Pick up Saturday at 10" in told
        assert 'never "he" or "she"' in told
        assert "Confirmation: Order 12, under Dana" in told and "Total price: $40" in told
        assert "Never agree to a fee" in told and "accept_offer" not in told
        tools = {tool["name"] for tool in claude.requests[-2]["tools"]}
        assert "accept_offer" not in tools

        placed, changed = (await results(client, request))["contacts"][-2:]
        assert placed["outcome"] == "ordered" and placed["next_step"]
        assert changed["outcome"] == "settled"
        assert changed["next_step"] == "The order is changed. Ready: Saturday at 10 AM."
        # The new time replaces the old one, for Claude and on the card.
        assert placed["order"]["ready_by"] == "Saturday at 10 AM"
        assert placed["quote"]["ready_by"] != "Saturday at 10 AM"
        card = await client.call_tool("watch_request", {"request_id": request["request_id"]})
        first, second = card.structured_content["calls"][-2:]
        assert first["order_changed"] and first["ready_now"] == "Saturday at 10 AM"
        assert not second["order_changed"] and second["ready_now"] is None

        with pytest.raises(ToolError, match="already ordered"):
            await ask_another(client, request, shops["Second"])

        # A fee is never accepted, so the order stays.
        await follow_up(client, request, "cancel")
        await answer(twilio, claude, outcome="not_settled", summary="It costs $10 to cancel.")
        placed, _, refused = (await results(client, request))["contacts"][-3:]
        assert placed["order"]["cancelled_at"] is None
        assert "order stays as it was" in refused["next_step"]

        await follow_up(client, request, "cancel", "The $10 fee is fine")
        await answer(twilio, claude, ready_by=None)
        status = await results(client, request)
        assert "cancelled" in status["contacts"][1]["next_step"]
        assert "order is cancelled" in status["contacts"][-1]["next_step"]
        with pytest.raises(ToolError, match="already cancelled"):
            await follow_up(client, request, "check")

        [listed] = (await client.call_tool("list_requests")).structured_content["result"]
        assert [c["order_cancelled"] for c in listed["contacts"]] == [False, True] + [False] * 3
        assert [c["follow_up"] for c in listed["contacts"]][2:] == ["change", "cancel", "cancel"]
        card = await client.call_tool("watch_request", {"request_id": request["request_id"]})
        calls = card.structured_content["calls"]
        assert calls[1]["order_cancelled"] and calls[-1]["follow_up"] == "cancel"
        assert card.structured_content["is_over"]


async def test_a_result_is_read_back_once(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        request = await ordered(client, twilio, claude, shops["Vendor"])
        await follow_up(client, request, "change", "Pick up Saturday at 10")
        async with on_the_phone(contact_of(twilio.sent("Calls")[-1])) as line:
            await say(line, "Hello, Vendor.")
            await listen(line)
            for reply, was_read_back in [
                ("Can you make it Saturday at 10, and does that cost extra?", False),
                ("So it is Saturday at 10, at no extra cost. Do I have that right?", False),
                ("Great.", True),
            ]:
                claude.script = [reply]
                await say(line, "Yes, we can.")
                await listen(line)
                told = "already read the result back" in claude.requests[-1]["system"]
                assert told == was_read_back


@pytest.mark.parametrize("has_order", [True, False])
async def test_a_dropped_order_call_is_cleared_up(
    server, connect, shops, twilio, claude, has_order
):
    async with mcp(server, connect()) as client:
        request = await ordered(client, twilio, claude, shops["Vendor"], outcome="no_answer")
        assert (await results(client, request))["contacts"][-1]["outcome"] == "unclear"
        with pytest.raises(ToolError, match="Check that first"):
            await follow_up(client, request, "cancel")
        await follow_up(client, request, "check")
        await answer(twilio, claude, has_order=has_order, ready_by=None)
        quote, placed, checked = (await results(client, request))["contacts"]
        assert placed["outcome"] == ("ordered" if has_order else "failed")
        if not has_order:
            assert "does not have the order" in checked["next_step"]
            assert (await order(client, quote))["business"] == "Vendor (demo)"


async def test_a_shop_that_missed_the_call_can_call_back(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        request = await ordered(client, twilio, claude, shops["Vendor"])
        await follow_up(client, request, "check")
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        status = await results(client, request)
        # The person decides if the shop is called again.
        assert status["planned"] == []
        assert "Nobody picked up your phone." in status["contacts"][-1]["next_step"]

        inbound = f"{settings.public_url}/twilio/voice/inbound"
        said = (await post(inbound, From=VENDOR, CallSid="CA-follow-up")).text
        assert "ConversationRelay" in said
        [kind] = db.execute(
            "select f.kind from follow_ups f join contacts c on c.id = f.contact_id"
            " where c.callback_of is not null and c.to_number = %s",
            [VENDOR],
        ).fetchone()
        assert kind == "check"
        # Once is enough.
        assert "ConversationRelay" not in (await post(inbound, From=VENDOR, CallSid="CA2")).text


async def test_a_deleted_request_takes_its_follow_ups_along(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        request = await ordered(client, twilio, claude, shops["Vendor"])
        await follow_up(client, request, "cancel", "Dana changed plans")
        await answer(twilio, claude)
        db.execute("update requests set user_id = null where id = %s", [request["request_id"]])
        left = db.execute(
            "select 1 from follow_ups f join contacts c on c.id = f.contact_id"
            " where c.request_id = %s",
            [request["request_id"]],
        ).fetchall()
        db.execute("delete from requests where id = %s", [request["request_id"]])
        assert left == []
