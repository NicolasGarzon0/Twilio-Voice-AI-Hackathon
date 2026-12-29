"""The live call card: what it shows, and what a person can do from it during a call."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from fastmcp.exceptions import ToolError
from test_agent import (  # noqa: F401
    REVIEW,
    VENDOR,
    ask,
    claude,
    contact_of,
    listen,
    make_due,
    mcp,
    missed,
    on_the_phone,
    post,
    results,
    say,
    shops,
    twilio,
)

from offline_commerce.agent import store, voice

UI = "io.modelcontextprotocol/ui"
QUESTION = (
    "ask_customer",
    {"question": "They only have vanilla. Is that fine?", "options": ["Yes", "No"]},
)


async def watch(client, request, **options):
    arguments = {"request_id": request["request_id"], **options}
    result = await client.call_tool("watch_request", arguments)
    return result.structured_content


async def until(check):
    """Wait for something the server does in the background."""
    for _ in range(100):
        if found := await check():
            return found
        await asyncio.sleep(0.1)
    raise AssertionError("It never happened")


@asynccontextmanager
async def watched_call(client, twilio, claude, shop, *, watching=True):
    """A quote call that got past the introduction, with the card open or not."""
    request = await ask(client, shop)
    if watching:
        await watch(client, request)
    call = twilio.sent("Calls")[-1]
    async with on_the_phone(contact_of(call)) as line:
        await say(line, "Hello.")
        await listen(line)
        await asyncio.sleep(0.5)  # Time to learn whether the card is open.
        yield request, call, line


async def question_on_card(client, request):
    async def look():
        return (await watch(client, request))["calls"][0]["question"]

    return await until(look)


def tools_offered(claude):
    return [tool["name"] for tool in claude.requests[-1]["tools"]]


async def test_claude_gets_the_page_and_never_sees_its_tools(server, connect):
    async with mcp(server, connect()) as client:
        listed = {tool.name: (tool.meta or {}).get("ui", {}) for tool in await client.list_tools()}
        for name in ("request_quotes", "place_order"):
            assert listed[name] == {"resourceUri": "ui://ringaround/calls.html"}
        for name in ("watch_request", "hang_up_call", "answer_question", "approve_order"):
            assert listed[name]["visibility"] == ["app"]
        [page] = await client.read_resource("ui://ringaround/calls.html")
        assert page.mime_type == "text/html;profile=mcp-app"
        assert "ui/initialize" in page.text


async def test_claude_is_told_when_there_is_a_card(server, connect, shops, twilio):
    async with mcp(server, connect()) as client:
        assert (await ask(client, shops["Vendor"]))["live_card"] is False
    token = connect()
    async with httpx.AsyncClient() as http:
        response = await http.post(
            f"{server}/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2026-07-28",
                "Mcp-Method": "tools/call",
                "Mcp-Name": "request_quotes",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "request_quotes",
                    "arguments": {
                        "business_ids": [shops["Second"]],
                        "item": "a tuned xylophone",
                        "user_left_open": ["details", "date", "budget"],
                    },
                    "_meta": {
                        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientInfo": {"name": "Claude", "version": "1"},
                        "io.modelcontextprotocol/clientCapabilities": {
                            "extensions": {UI: {"mimeTypes": ["text/html;profile=mcp-app"]}}
                        },
                    },
                },
            },
        )
    assert response.json()["result"]["structuredContent"]["live_card"] is True, response.text


async def test_the_transcript_shows_while_the_call_runs(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"])
        [ringing] = (await watch(client, request))["calls"]
        assert (ringing["status"], ringing["lines"], ringing["seconds"]) == ("queued", [], None)

        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello, Vendor.")
            await listen(line)

            async def two_lines():
                [live] = (await watch(client, request))["calls"]
                return live if len(live["lines"]) == 2 else None

            live = await until(two_lines)
            assert live["status"] == "active" and live["seconds"] >= 0
            assert [said["speaker"] for said in live["lines"]] == ["business", "agent"]
            assert not live["can_order"]


async def test_hanging_up_keeps_what_was_said(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, call, _):
            contact = contact_of(call)
            await client.call_tool("hang_up_call", {"contact_id": contact})
            assert twilio.requests[-1][2] == {"Status": "completed"}
        claude.script = [REVIEW]
        await post(call["StatusCallback"], CallStatus="completed")
        [over] = (await watch(client, request))["calls"]
        assert (over["status"], over["outcome"]) == ("finished", "quoted")
        assert over["can_order"] and over["quote"]["price"] == 40
        assert "order it at $40" in over["next_step"]
        db.execute("update quotes set created_at = now() - interval '8 days'")
        assert not (await watch(client, request))["calls"][0]["can_order"]


async def test_hanging_up_while_it_rings(server, connect, shops, twilio):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"])
        contact = contact_of(twilio.sent("Calls")[-1])
        await client.call_tool("hang_up_call", {"contact_id": contact})
        [over] = (await watch(client, request))["calls"]
        assert (over["status"], over["outcome"]) == ("finished", "cancelled")


async def test_approving_an_order_on_the_card(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, call, _):
            pass
        claude.script = [REVIEW]
        await post(call["StatusCallback"], CallStatus="completed")
        [quoted] = (await watch(client, request))["calls"]
        approval = {"quote_id": quoted["quote"]["quote_id"], "approved_price": 40}
        with pytest.raises(ToolError, match=r"quote is for \$40"):
            await client.call_tool("approve_order", {**approval, "approved_price": 45})
        await client.call_tool("approve_order", {**approval, "share_phone": True})
        quoted, ordering = (await watch(client, request))["calls"]
        assert not quoted["can_order"]
        assert (ordering["status"], ordering["approved_price"]) == ("queued", 40)
        row = await store.get_contact(id=ordering["contact_id"])
        assert row["orders"]["customer_phone"] == "+16025550100"  # From their profile.


async def test_the_agent_asks_and_passes_the_answer_on(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, _, line):
            claude.script = [("", QUESTION), "Dana says vanilla is fine."]
            await say(line, "We only have vanilla.")
            assert await listen(line) == "One moment, let me ask Dana."
            assert "ask_customer" in tools_offered(claude)

            question = await question_on_card(client, request)
            assert question["body"] == "They only have vanilla. Is that fine?"
            assert question["options"] == ["Yes", "No"]
            answer = {"question_id": question["question_id"], "answer": "Yes, but add sprinkles"}
            await client.call_tool("answer_question", answer)

            assert await listen(line) == "Dana says vanilla is fine."
            assert "Yes, but add sprinkles" in str(claude.requests[-1]["messages"][-1])
            [call] = (await watch(client, request))["calls"]
            assert call["question"] is None
            with pytest.raises(ToolError, match="moved on"):
                await client.call_tool("answer_question", answer)

        # The chat never saw the card, so the results say what was agreed there.
        status = await client.call_tool("get_request", {"request_id": request["request_id"]})
        [contact] = status.structured_content["contacts"]
        assert contact["customer_answers"] == [
            {"question": question["body"], "answer": answer["answer"]}
        ]


async def test_no_answer_never_leaves_the_shop_waiting(
    server, connect, shops, twilio, claude, monkeypatch
):
    monkeypatch.setattr(voice, "ANSWER_SECONDS", 3)
    monkeypatch.setattr(voice, "ANSWER_PATIENCE", 1)
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (_, _, line):
            claude.script = [("", QUESTION), "I will check with Dana later."]
            await say(line, "We only have vanilla.")
            assert await listen(line) == "One moment, let me ask Dana."
            assert "still checking with Dana" in await listen(line)
            assert await listen(line) == "I will check with Dana later."
            assert "did not answer in time" in str(claude.requests[-1]["messages"][-1])


async def test_the_shop_can_talk_while_it_waits(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, _, line):
            claude.script = [("", QUESTION), "Thank you for waiting.", "Dana says yes."]
            await say(line, "We only have vanilla.")
            await listen(line)
            await say(line, "Sure, take your time.")
            assert await listen(line) == "Thank you for waiting."
            assert "ask_customer" not in tools_offered(claude)  # One at a time.
            question = await question_on_card(client, request)
            await client.call_tool(
                "answer_question", {"question_id": question["question_id"], "answer": "Yes"}
            )
            assert await listen(line) == "Dana says yes."


async def test_nobody_is_asked_when_the_card_is_closed(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"], watching=False) as (
            _, _, line,
        ):  # fmt: skip
            claude.script = ["What would it cost?"]
            await say(line, "We only have vanilla.")
            await listen(line)
            assert "ask_customer" not in tools_offered(claude)


async def test_a_call_that_ends_takes_its_question_along(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, call, line):
            claude.script = [("", QUESTION)]
            await say(line, "We only have vanilla.")
            await listen(line)
            question = await question_on_card(client, request)

        async def closed():
            return db.execute(
                "select closed_at from questions where id = %s", [question["question_id"]]
            ).fetchone()[0]

        await until(closed)


async def test_other_people_cannot_use_the_card(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, call, line):
            claude.script = [("", QUESTION)]
            await say(line, "We only have vanilla.")
            await listen(line)
            question = await question_on_card(client, request)
            for tool, arguments in (
                ("watch_request", {"request_id": request["request_id"]}),
                ("hang_up_call", {"contact_id": contact_of(call)}),
                ("answer_question", {"question_id": question["question_id"], "answer": "No"}),
            ):
                with pytest.raises(ToolError, match="No such"):
                    await stranger.call_tool(tool, arguments)


async def test_deleting_an_account_erases_the_questions(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        async with watched_call(client, twilio, claude, shops["Vendor"]) as (request, _, line):
            claude.script = [("", QUESTION)]
            await say(line, "We only have vanilla.")
            await listen(line)
            question = await question_on_card(client, request)
        [owner] = db.execute(
            "select user_id from requests where id = %s", [request["request_id"]]
        ).fetchone()
        db.execute("delete from auth.users where id = %s", [owner])
        left = db.execute("select 1 from questions where id = %s", [question["question_id"]])
        assert left.fetchone() is None


async def test_the_card_shows_a_retry_and_then_its_call(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        card = await watch(client, request)
        [planned] = card["planned"]
        assert (planned["business"], planned["is_retry"]) == ("Vendor (demo)", True)
        assert "rings once more by itself" in card["calls"][0]["next_step"]
        await make_due(db, server)
        card = await watch(client, request)
        assert card["planned"] == []
        assert [call["status"] for call in card["calls"]] == ["finished", "queued"]


async def test_a_shop_that_calls_back_can_put_a_question_on_the_card(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        await make_due(db, server)
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        card = await watch(client, request)
        # Every call is over and none is planned, but the shop can still call back.
        assert not card["is_over"] and card["planned"] == []
        assert [call["is_replaced"] for call in card["calls"]] == [True, False]
        assert card["calls"][1]["is_retry"]

        await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA7")
        follow = twilio.requests[-1][2]["StatusCallback"]
        async with on_the_phone(contact_of({"Url": follow})) as line:
            await listen(line)
            await asyncio.sleep(0.5)  # Time to learn that the card is open.
            claude.script = [("", QUESTION), "Vanilla is fine."]
            await say(line, "We only have vanilla.")
            await listen(line)
            card = await watch(client, request)
            newest = card["calls"][-1]
            assert newest["they_called"] and newest["question"]["options"] == ["Yes", "No"]
            question = {"question_id": newest["question"]["question_id"], "answer": "Yes"}
            await client.call_tool("answer_question", question)
            assert await listen(line) == "Vanilla is fine."
        claude.script = [REVIEW]
        await post(follow, CallStatus="completed")
        card = await watch(client, request)
        assert [call["is_replaced"] for call in card["calls"]] == [True, True, False]
        assert card["calls"][-1]["can_order"] and not card["is_over"]


async def test_only_a_card_on_screen_counts_as_open(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        await watch(client, request, on_screen=False)
        assert not (await results(client, request))["card_is_open"]
        await watch(client, request)
        assert (await results(client, request))["card_is_open"]
