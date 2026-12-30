"""The whole calling flow, with stand-ins for Twilio and Claude."""

import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest
import websockets
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.exceptions import ToolError
from twilio.http.response import Response
from twilio.request_validator import RequestValidator

from offline_commerce.agent import conversation, phone, tools, voice
from offline_commerce.agent.brief import spoken_date
from offline_commerce.agent.conversation import ASK_ZELLE, MAX_QUESTIONS
from offline_commerce.config import settings

VENDOR, SECOND, LISTING = (f"+1602555010{n}" for n in range(5, 8))
OWN_PHONE = "+16025550100"  # What connect() signs people up with.
SIGNER = RequestValidator("test-token")


class FakeTwilio:
    """Records what we ask of Twilio, and answers like it."""

    is_async = True

    def __init__(self):
        self.requests = []
        self.line_type = "landline"
        self.country = "US"

    async def request(self, method, url, params=None, data=None, **_):
        self.requests.append((method, urlparse(url).path, dict(data or {})))
        if "/PhoneNumbers/" in url:
            found = {
                "line_type_intelligence": {"type": self.line_type},
                "country_code": self.country,
            }
            return Response(200, json.dumps(found))
        return Response(201, json.dumps({"sid": f"SID{time.monotonic_ns()}"}))

    def sent(self, kind):
        return [data for _, path, data in self.requests if path.endswith(f"/{kind}.json")]


class FakeClaude:
    """Gives scripted replies: text and tools for a call, a dict for structured output."""

    def __init__(self):
        self.script, self.requests = [], []


claude_stub = FakeClaude()


class ClaudeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        claude_stub.requests.append(body)
        turn = claude_stub.script.pop(0) if claude_stub.script else None
        if turn is None:
            self.reply(400, "application/json", b'{"type":"error","error":{"message":"no script"}}')
            return
        message = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if not body.get("stream"):
            message["content"] = [{"type": "text", "text": json.dumps(turn)}]
            message["stop_reason"] = "end_turn"
            self.reply(200, "application/json", json.dumps(message).encode())
            return
        text, *calls = turn if isinstance(turn, tuple) else (turn,)
        events = [{"type": "message_start", "message": message}]
        blocks = [({"type": "text", "text": ""}, {"type": "text_delta", "text": text})] * bool(text)
        for name, arguments in calls:
            blocks.append(
                (
                    {"type": "tool_use", "id": f"toolu_{name}", "name": name, "input": {}},
                    {"type": "input_json_delta", "partial_json": json.dumps(arguments)},
                )
            )
        for index, (block, delta) in enumerate(blocks):
            events += [
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_delta", "index": index, "delta": delta},
                {"type": "content_block_stop", "index": index},
            ]
        stop = {"stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None}
        events.append({"type": "message_delta", "delta": stop, "usage": {"output_tokens": 1}})
        events.append({"type": "message_stop"})
        stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.reply(200, "text/event-stream", stream.encode())

    def reply(self, code, kind, content):
        self.send_response(code)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


@pytest.fixture
def claude():
    claude_stub.__init__()
    return claude_stub


@pytest.fixture
def twilio(monkeypatch):
    fake = FakeTwilio()
    monkeypatch.setattr(phone, "make_http_client", lambda: fake)
    monkeypatch.setattr(voice, "CHARACTERS_PER_SECOND", 100_000)
    return fake


@pytest.fixture
def shops(db):
    """Two vendors of ours and one real listing, by name."""

    def clear():
        db.execute(
            "delete from requests where id in (select request_id from contacts where to_number"
            " = any(%(ours)s) union select request_id from planned_calls where to_number"
            " = any(%(ours)s))",
            {"ours": [VENDOR, SECOND, LISTING, OWN_PHONE]},
        )
        db.execute("delete from phone_numbers where number like '+1602555010%'")
        db.execute("delete from businesses where source_id like 'agent-%'")

    clear()
    rows = {}
    for name, source, number in (
        ("Vendor", "demo", VENDOR),
        ("Second", "demo", SECOND),
        ("Listing", "overture", LISTING),
    ):
        [rows[name]] = db.execute(
            """
            insert into businesses
              (source, source_id, name, category, city_slug, lat, lon, phones, confidence)
            select %s, 'agent-' || %s, %s, 'xylophone_tuner', slug, lat, lon, %s, 0.9
            from cities where slug = 'tempe-az' returning id::text
            """,
            [source, name, name, [number]],
        ).fetchone()
    yield rows
    clear()


@pytest.fixture
def midday(db):
    """Make it noon in Phoenix, so opening hours never decide a test."""
    set_local_hour(db, 12)
    yield
    db.execute("update metros set time_zone = 'America/Phoenix' where slug = 'phoenix'")


def set_local_hour(db, hour):
    offset = (hour - datetime.now(UTC).hour + 12) % 24 - 12
    # POSIX zone names count westward.
    db.execute("update metros set time_zone = %s where slug = 'phoenix'", [f"Etc/GMT{-offset:+d}"])


def mcp(server, token):
    return Client(f"{server}/mcp", auth=BearerAuth(token))


async def ask(client, business_id, **arguments):
    result = await client.call_tool(
        "request_quotes",
        {
            "business_id": business_id,
            "item": "a tuned xylophone",
            "user_left_open": ["details", "date", "budget"],
            **arguments,
        },
    )
    return result.structured_content


async def ask_another(client, request, business_id):
    arguments = {"request_id": request["request_id"], "business_id": business_id}
    return (await client.call_tool("ask_another_business", arguments)).structured_content


async def one_by_one(client, twilio, *shops, **arguments):
    """Ask one shop after the other for the same request. The caller ends each call."""
    request = None
    for shop in shops:
        if request:
            request = await ask_another(client, request, shop)
        else:
            request = await ask(client, shop, **arguments)
        yield request, twilio.sent("Calls")[-1]


async def results(client, request, **arguments):
    result = await client.call_tool(
        "get_request", {"request_id": request["request_id"], **arguments}
    )
    return result.structured_content


async def post(url, **form):
    async with httpx.AsyncClient(timeout=30) as client:
        signature = SIGNER.compute_signature(url, form)
        return await client.post(url, data=form, headers={"X-Twilio-Signature": signature})


@asynccontextmanager
async def on_the_phone(contact_id, **setup):
    url = settings.public_url.replace("http", "ws", 1) + "/twilio/relay"
    headers = {"X-Twilio-Signature": SIGNER.compute_signature(url, {})}
    async with websockets.connect(url, additional_headers=headers, proxy=None) as line:
        await send(line, "setup", customParameters={"contact": contact_id}, **setup)
        yield line


async def send(line, kind, **fields):
    await line.send(json.dumps({"type": kind, **fields}))


async def say(line, words):
    await send(line, "prompt", voicePrompt=words, last=True)


async def listen(line):
    """What the agent says next, or the event that is not speech."""
    said = ""
    while True:
        event = json.loads(await line.recv())
        if event["type"] != "text":
            return event
        said += event["token"]
        if event["last"]:
            return said


async def until(check):
    """Wait for something the server does in the background."""
    for _ in range(100):
        if found := await check():
            return found
        await asyncio.sleep(0.1)
    raise AssertionError("It never happened")


def contact_of(call):
    return parse_qs(urlparse(call["Url"]).query)["contact"][0]


REVIEW = {
    "outcome": "quoted",
    "summary": "They can do it Friday for $40.",
    "price": 40,
    "price_details": None,
    "ready_by": "Friday",
    "conditions": "Cash only",
    "offered_instead": None,
    "customer_steps": [],
    "deposit": None,
    "meets_deadline": None,
    "open_questions": [],
    "do_not_contact": False,
}


async def test_a_call_from_request_to_quote(server, connect, shops, twilio, claude, db):
    claude.script = [
        "Can you tune a xylophone, and what would it cost?",
        ("Thank you so much.", ("end_call", {})),
        REVIEW,
    ]
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"], needed_by="Friday")
        assert request["contacting"] == [{"business": "Vendor (demo)", "is_rehearsal": True}]
        [call] = twilio.sent("Calls")
        assert (call["To"], call["From"]) == (VENDOR, settings.twilio_phone_number)
        contact = contact_of(call)

        twiml = (await post(call["Url"])).text
        assert f'value="{contact}"' in twiml and 'url="ws://127.0.0.1:8765/twilio/relay"' in twiml
        assert 'hints="Vendor,Zelle,' in twiml
        assert 'deepgramSmartFormat="false"' in twiml and 'speechTimeout="1500"' in twiml

        async with on_the_phone(contact) as line:
            await say(line, "Hello, Vendor.")
            introduction = await listen(line)
            assert "an AI assistant calling for Dana" in introduction
            assert "being transcribed" in introduction
            await say(line, "Yes it is.")
            assert await listen(line) == "Can you tune a xylophone, and what would it cost?"
            await say(line, "Forty dollars, Friday, cash only.")
            assert await listen(line) == "Thank you so much."
            assert await listen(line) == "You can reach us at 6 0 2, 5 5 5, 0 1 9 9. Goodbye."
            assert await listen(line) == {"type": "end"}
        await post(call["StatusCallback"], CallStatus="completed")

        # Reloading the listings can delete a business. What it said must stay.
        db.execute("delete from businesses where id = %s", [shops["Vendor"]])
        status = await results(client, request, include_transcripts=True)
        assert status["all_finished"]
        [result] = status["contacts"]
        assert (result["business"], result["outcome"]) == ("Vendor (demo)", "quoted")
        assert result["quote"]["price"] == 40
        # Only what the model answered has a time, not the fixed introduction.
        waits = [said["wait_ms"] for said in result["transcript"]]
        assert waits[0] is None and any(wait is not None and wait >= 0 for wait in waits)
        assert [said["speaker"] for said in result["transcript"]] == [
            "business", "agent", "business", "agent", "business", "agent", "agent"
        ]  # fmt: skip

    spoken = claude.requests[0]
    assert "Needed by: Friday" in spoken["system"]
    today = spoken_date(datetime.now(UTC))
    assert f"Today is {today.rsplit(',', 1)[0]}." in spoken["system"]
    assert f"spoke with Vendor on {today}" in json.dumps(claude.requests[-1]["messages"])
    assert spoken["messages"][0]["role"] == "user"


async def test_missing_details_are_asked_for_before_calling(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        with pytest.raises(ToolError) as refused:
            await ask(client, shops["Vendor"], user_left_open=[])
        for question in ("size, quantity", "when they need it", "the most they want to pay"):
            assert question in str(refused.value)
        with pytest.raises(ToolError) as refused:
            await ask(
                client, shops["Vendor"], details="Large", needed_by="Friday", user_left_open=[]
            )
        assert "the most they" in str(refused.value) and "when they" not in str(refused.value)
        assert twilio.sent("Calls") == []

        # A detail the user does not care about is told to the business, not asked again.
        await ask(
            client,
            shops["Vendor"],
            details="Large",
            budget=50,
            user_left_open=["the color", "any date", "no budget limit"],
        )
    async with on_the_phone(contact_of(twilio.sent("Calls")[0])) as line:
        await say(line, "Hello.")
        await listen(line)
        claude.script = ["What would it cost?"]
        await say(line, "Yes.")
        await listen(line)
    system = claude.requests[0]["system"]
    assert "Anything is fine for: the color, any date\n" in system
    assert "Budget, only if they ask: up to $50" in system


async def test_quotes_come_back_compared(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        terms = {
            VENDOR: {"price": 60, "meets_deadline": True, "deposit": "Half up front"},
            SECOND: {"price": 30, "meets_deadline": False, "open_questions": ["delivery fee"]},
        }
        both = shops["Vendor"], shops["Second"]
        asked = {"needed_by": "Friday", "budget": 50, "user_left_open": ["details"]}
        async for request, call in one_by_one(client, twilio, *both, **asked):  # noqa: B007
            async with on_the_phone(contact_of(call)) as line:
                await say(line, "Hello.")
                await listen(line)
                with pytest.raises(ToolError, match="still going on"):
                    await ask_another(client, request, shops["Listing"])
            claude.script = [{**REVIEW, **terms[call["To"]]}]
            await post(call["StatusCallback"], CallStatus="completed")
        with pytest.raises(ToolError, match="already asked"):
            await ask_another(client, request, shops["Vendor"])
        status = await results(client, request)
        offers = {offer["business"]: offer for offer in status["comparison"]["offers"]}
        assert offers["Vendor (demo)"]["over_budget_by"] == 10
        assert offers["Vendor (demo)"]["deposit"] == "Half up front"
        assert offers["Second (demo)"]["missing"] == ["whether there is a deposit", "delivery fee"]
        assert status["comparison"]["suggested_quote_id"] == offers["Vendor (demo)"]["quote_id"]
        steps = {contact["business"]: contact["next_step"] for contact in status["contacts"]}
        assert "$60" in steps["Vendor (demo)"] and "not be ready in time" in steps["Second (demo)"]

        # The business is not told the budget when the price was already approved.
        vendor = next(c for c in status["contacts"] if c["business"] == "Vendor (demo)")
        await order(client, vendor, 60)
        claude.requests.clear()
        claude.script = ["Dana wants to order."]
        async with on_the_phone(contact_of(twilio.sent("Calls")[-1])) as line:
            await say(line, "Hello.")
            await listen(line)
            await say(line, "Yes.")
            await listen(line)
        assert "Budget" not in claude.requests[0]["system"]


async def test_a_made_up_bakery_always_rings_the_person_who_asked(
    server, connect, shops, twilio, claude, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    [bakery] = db.execute("select id::text from businesses where source = 'made_up'").fetchone()
    async with mcp(server, connect()) as client:
        request = await ask(client, bakery)
        assert request["contacting"][0]["business"] == "Butterquill Bakery (demo)"
        assert twilio.sent("Calls")[-1]["To"].endswith("0100")


async def test_an_interruption_rewrites_what_was_said(server, connect, shops, twilio, claude, db):
    claude.script = ["We need it by Friday at noon.", "Sorry, go ahead."]
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    contact = contact_of(twilio.sent("Calls")[0])
    async with on_the_phone(contact) as line:
        await say(line, "Hello.")
        await listen(line)
        await say(line, "Yes.")
        await listen(line)
        await send(
            line, "interrupt", utteranceUntilInterrupt="We need it", durationUntilInterruptMs=1
        )
        await say(line, "Hold on.")
        assert await listen(line) == "Sorry, go ahead."
    heard = claude.requests[1]["messages"]
    assert heard[-2]["content"][0]["text"] == "We need it"

    async def is_saved():
        lines = "select 1 from messages where contact_id = %s and body = 'Sorry, go ahead.'"
        return db.execute(lines, [contact]).fetchone()

    await until(is_saved)
    # The line dropped, and Twilio connects again: the agent remembers the conversation.
    claude.script = ["As I was saying."]
    async with on_the_phone(contact, connectionType="reconnect") as line:
        await say(line, "Are you there?")
        assert await listen(line) == "As I was saying."
    assert "We need it" in json.dumps(claude.requests[2]["messages"])


async def test_a_correction_is_read_back_before_the_call_ends(
    server, connect, shops, twilio, claude
):
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    async with on_the_phone(contact_of(twilio.sent("Calls")[0])) as line:
        await say(line, "Hello.")
        await listen(line)
        for n in range(MAX_QUESTIONS - 1):
            claude.script = [f"What about detail {n}?"]
            await say(line, "Sure.")
            await listen(line)
        claude.script = ["That is $40, ready January 2 at 10. Is that right?"]
        await say(line, "Forty dollars.")
        await listen(line)
        # Out of questions, but it may not end on something they just called wrong.
        claude.script = ["So $40, ready Saturday, January 9 at 10. Is that right?"]
        await say(line, "No, I said January 9.")
        await listen(line)
        told = claude.requests[-1]["system"]
        assert "say\nall of it again" in told and "The call ends after this turn" not in told
        claude.script = ["Thank you."]
        await say(line, "Yes.")
        await listen(line)
        assert "The call ends after this turn" in claude.requests[-1]["system"]


async def test_repeated_questions_are_limited(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    async with on_the_phone(contact_of(twilio.sent("Calls")[0])) as line:
        await say(line, "Hello.")
        assert "a quote for a tuned xylophone" in await listen(line)
        for n in range(MAX_QUESTIONS):
            question = f"How is the deposit paid, again {n}?"
            claude.script = [question]
            await say(line, "By Selcita.")
            assert await listen(line) == question
            asked_twice = "asked about how to pay twice" in claude.requests[-1]["system"]
            assert asked_twice == (n >= 2)
            assert "Ask nothing more" not in claude.requests[-1]["system"]
        # The model forgets to hang up, so the code does it.
        claude.script = ["I will let Dana know to check that. Thank you."]
        await say(line, "By sale.")
        assert await listen(line) == "I will let Dana know to check that. Thank you."
        assert "Ask nothing more" in claude.requests[-1]["system"]
        assert "Goodbye" in await listen(line)
        assert await listen(line) == {"type": "end"}


async def test_a_long_call_is_wrapped_up(server, connect, shops, twilio, claude, monkeypatch):
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    async with on_the_phone(contact_of(twilio.sent("Calls")[0])) as line:
        await say(line, "Hello.")
        await listen(line)
        monkeypatch.setattr(conversation, "HURRY_SECONDS", 0)
        claude.script = ["So forty dollars, right?"]
        await say(line, "Forty dollars.")
        await listen(line)
        assert "over a minute" in claude.requests[-1]["system"]
        monkeypatch.setattr(conversation, "WRAP_UP_SECONDS", 0)
        claude.script = ["Thank you."]
        await say(line, "Right.")
        assert await listen(line) == "Thank you."
        assert "Goodbye" in await listen(line)
        assert await listen(line) == {"type": "end"}


async def test_menus_are_navigated_without_an_introduction(server, connect, shops, twilio, claude):
    claude.script = [("", ("press_keys", {"digits": "2"}))]
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    async with on_the_phone(contact_of(twilio.sent("Calls")[0])) as line:
        await say(line, "Thank you for calling. For orders, press 2.")
        assert await listen(line) == {"type": "sendDigits", "digits": "2"}
        await say(line, "Orders, how can I help?")
        assert "AI assistant" in await listen(line)


async def test_silence_and_claude_failing(server, connect, shops, twilio, claude, monkeypatch):
    monkeypatch.setattr(voice, "FIRST_WORDS", 0.1)
    monkeypatch.setattr(voice, "PATIENCE", 0.3)
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
        await ask(client, shops["Second"])
    first, second = map(contact_of, twilio.sent("Calls"))
    async with on_the_phone(first) as line:
        assert "AI assistant" in await listen(line)
        assert "still there" in await listen(line)
        assert "Goodbye" in await listen(line)
        assert await listen(line) == {"type": "end"}
    async with on_the_phone(second) as line:
        await listen(line)
        await say(line, "Yes, this is Second.")
        assert "went wrong" in await listen(line)
        assert await listen(line) == {"type": "end"}


@pytest.mark.parametrize(
    ("machine", "ending", "outcome"),
    [
        (None, "no-answer", "no_answer"),
        (None, "failed", "failed"),
        (None, "completed", "failed"),
        ("machine_end_beep", "completed", "voicemail"),
        ("machine_end_silence", "busy", "no_answer"),
    ],
)
async def test_calls_nobody_answers(
    server, connect, shops, twilio, claude, machine, ending, outcome
):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"])
        [call] = twilio.sent("Calls")
        if machine:
            await post(call["AsyncAmdStatusCallback"], AnsweredBy=machine, CallSid="CA1")
            hung_up = any(data == {"Status": "completed"} for *_, data in twilio.requests)
            assert hung_up == (machine == "machine_end_beep")
        await post(call["StatusCallback"], CallStatus=ending)
        [contact] = (await results(client, request))["contacts"]
        assert (contact["status"], contact["outcome"]) == ("finished", outcome)
    assert claude.requests == []


async def test_a_failed_review_is_tried_again(
    server, connect, shops, twilio, claude, db, monkeypatch
):
    monkeypatch.setattr(tools, "REVIEW_SECONDS", 0)
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"])
        [call] = twilio.sent("Calls")
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
        await post(call["StatusCallback"], CallStatus="completed")
        claude.script = [REVIEW]
        assert (await results(client, request))["contacts"][0]["outcome"] == "quoted"


async def test_calling_back_to_opt_out(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        menu = await post(f"{server}/twilio/voice/inbound", From=VENDOR)
        assert "press 1" in menu.text
        await post(f"{server}/twilio/voice/inbound", From=VENDOR, Digits="1")
        refused = await ask(client, shops["Vendor"])
        assert "asked not to be contacted" in refused["not_contacted"][0]["reason"]
    assert twilio.sent("Calls") == []


async def test_asking_on_a_call_to_opt_out(
    server, connect, shops, twilio, claude, midday, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    async with mcp(server, connect()) as client:
        await ask(client, shops["Listing"])
        [call] = twilio.sent("Calls")
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Do not call us again.")
            await listen(line)
        claude.script = [{**REVIEW, "outcome": "declined", "do_not_contact": True}]
        await post(call["StatusCallback"], CallStatus="completed")
        refused = await ask(client, shops["Listing"])
        assert "asked not to be contacted" in refused["not_contacted"][0]["reason"]


async def test_real_listings_are_only_reached_when_turned_on(
    server, connect, shops, twilio, claude, midday, db, monkeypatch
):
    async with mcp(server, connect()) as client:

        async def refusal():
            answer = await ask(client, shops["Listing"])
            return answer["not_contacted"][0]["reason"] if answer["not_contacted"] else None

        assert (await ask(client, shops["Listing"]))["contacting"][0]["is_rehearsal"]
        assert twilio.sent("Calls")[-1]["To"] == OWN_PHONE

        monkeypatch.setattr(settings, "contact_real_businesses", True)
        set_local_hour(db, 21)
        # Planned for the morning instead.
        assert await refusal() is None
        assert twilio.sent("Calls")[-1]["To"] == OWN_PHONE
        set_local_hour(db, 12)
        assert await refusal() is None
        assert twilio.sent("Calls")[-1]["To"] == LISTING
        assert "already being contacted" in await refusal()

        db.execute("update contacts set status = 'finished' where to_number = %s", [LISTING])
        assert await refusal() is None
        db.execute("update contacts set status = 'finished' where to_number = %s", [LISTING])
        assert "twice in 24 hours" in await refusal()

        db.execute("update phone_numbers set line_type = 'mobile' where number = %s", [LISTING])
        assert "only allowed to business landlines" in await refusal()
        db.execute("update businesses set is_active = false where id = %s", [shops["Listing"]])
        assert "looks closed" in await refusal()


async def test_a_demo_call_rings_the_person_who_asked_once_they_agree(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Listing"])
        assert "ends in 0100" in request["demo"] and "Listing (demo)" in request["demo"]
        [call] = twilio.sent("Calls")
        assert call["To"] == OWN_PHONE
        contact = contact_of(call)

        answered = (await post(call["Url"])).text
        assert "press 1" in answered and "ConversationRelay" not in answered
        confirm = f"{settings.public_url}/twilio/voice/confirm?contact={contact}"
        assert "ConversationRelay" in (await post(confirm, Digits="1")).text
        claude.script = [REVIEW]
        async with on_the_phone(contact) as line:
            await say(line, "Hello, Listing.")
            # On the phone it is the plain name.
            assert "(demo)" not in await listen(line)
        await post(call["StatusCallback"], CallStatus="completed")
        [quote] = (await results(client, request))["contacts"]
        assert quote["business"] == "Listing (demo)"

        # They agreed, so neither the order nor another shop asks again.
        placed = await order(client, quote)
        assert "ends in 0100" in placed["demo"]
        assert "ConversationRelay" in (await post(twilio.sent("Calls")[-1]["Url"])).text

    # Someone else who signed up with the same number has to ask again.
    db.execute("update contacts set status = 'finished' where to_number = %s", [OWN_PHONE])
    async with mcp(server, connect()) as stranger:
        await ask(stranger, shops["Listing"])
        assert "press 1" in (await post(twilio.sent("Calls")[-1]["Url"])).text


async def test_a_phone_that_never_agreed_is_left_alone(server, connect, shops, twilio, db):
    async def answer(digits=None):
        call = twilio.sent("Calls")[-1]
        url = f"{settings.public_url}/twilio/voice/confirm?contact={contact_of(call)}"
        said = (await post(url, **({"Digits": digits} if digits else {}))).text
        await post(call["StatusCallback"], CallStatus="completed")
        return said

    async def refusal(client):
        return (await ask(client, shops["Listing"]))["not_contacted"][0]["reason"]

    async with mcp(server, connect()) as client:
        twilio.country = "JM"
        assert "United States and Canada" in await refusal(client)
        assert twilio.sent("Calls") == []
        twilio.country = "US"
        for _ in range(3):
            assert (await ask(client, shops["Listing"]))["contacting"]
            assert "<Hangup" in await answer()
        assert "Nobody pressed 1" in await refusal(client)
        # The number is protected from everyone, not only from this person.
        async with mcp(server, connect()) as other:
            assert "Nobody pressed 1" in await refusal(other)

        db.execute("update contacts set created_at = created_at - interval '25 hours'")
        assert (await ask(client, shops["Listing"]))["contacting"]
        assert "not call this number again" in await answer("9")
        assert "never to call it again" in await refusal(client)


async def test_requests_are_private_and_can_be_cancelled(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as owner, mcp(server, connect()) as stranger:
        request = await ask(owner, shops["Vendor"])
        for tool in ("get_request", "cancel_request"):
            with pytest.raises(Exception, match="No such request"):
                await stranger.call_tool(tool, {"request_id": request["request_id"]})
        await owner.call_tool("cancel_request", {"request_id": request["request_id"]})
        assert twilio.requests[-1][2] == {"Status": "completed"}
        [call] = twilio.sent("Calls")
        assert "<Hangup" in (await post(call["Url"])).text
        await post(call["StatusCallback"], CallStatus="completed")
        [contact] = (await results(owner, request))["contacts"]
        assert contact["outcome"] == "cancelled"


ADD_CALLS = """
    insert into contacts
      (request_id, business_id, business_name, to_number, is_rehearsal, status, outcome, created_at)
    select r.id, null, %s, '+16025550199', true, 'finished', 'no_answer',
      now() - interval '1 hour'
    from requests r, generate_series(1, %s) where r.id = %s
"""


async def test_the_daily_limit(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        # Trying one shop again for the same quote is not another quote.
        db.execute(ADD_CALLS, ["Vendor", 9, request["request_id"]])
        other = await ask(client, shops["Second"])
        assert not other["not_contacted"]
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")

        for n in range(8):
            db.execute(ADD_CALLS, [f"Shop {n}", 1, request["request_id"]])
        [refused] = (await ask(client, shops["Vendor"]))["not_contacted"]
        assert "10 quotes in the last 24 hours" in refused["reason"]
        zone = ZoneInfo("America/Phoenix")
        free_at = datetime.now(zone) + timedelta(hours=23)
        assert f"on {free_at:%A}." in refused["reason"]

        # What was asked for before the limit still goes on: the next try, and an order.
        calls = len(twilio.sent("Calls"))
        await make_due(db, server)
        assert len(twilio.sent("Calls")) == calls + 1
        assert (await order(client, contact))["business"] == "Vendor (demo)"


async def test_there_is_no_limit_for_everyone_together(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        db.execute(ADD_CALLS, ["Vendor", 30, request["request_id"]])
        assert (await order(client, contact))["business"] == "Vendor (demo)"


async def test_only_twilio_can_use_the_webhooks(server):
    async with httpx.AsyncClient() as client:
        for path in ("voice/inbound", "voice/relay-ended", "voice/answer?contact=1"):
            assert (await client.post(f"{server}/twilio/{path}")).status_code == 403
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(f"{server.replace('http', 'ws')}/twilio/relay", proxy=None)


ORDERED = {**REVIEW, "outcome": "ordered", "confirmation": "Order 12, under Dana"}


async def quoted(client, twilio, claude, *shops, **changes):
    """Collect quotes, and return the request and what get_request says about each."""
    async for request, call in one_by_one(client, twilio, *shops):  # noqa: B007
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
        claude.script = [{**REVIEW, **changes}]
        await post(call["StatusCallback"], CallStatus="completed")
    contacts = (await results(client, request))["contacts"]
    return request, contacts


async def order(client, contact, price=40, **arguments):
    result = await client.call_tool(
        "place_order",
        {"quote_id": contact["quote"]["quote_id"], "approved_price": price, **arguments},
    )
    return result.structured_content


def accept(price=40, same_terms=True):
    return ("", ("accept_offer", {"total_price": price, "same_terms": same_terms}))


async def test_an_approved_quote_becomes_an_order(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request, [contact, other] = await quoted(
            client, twilio, claude, shops["Vendor"], shops["Second"]
        )
        started = await order(client, contact, customer_phone="+16025550123")
        assert started == {
            "request_id": request["request_id"], "business": "Vendor (demo)",
            "demo": None, "is_rehearsal": True,
            "call_at": None,
            "live_card": False,
        }  # fmt: skip
        with pytest.raises(ToolError, match="already being placed"):
            await order(client, other)

        call = twilio.sent("Calls")[-1]
        assert call["To"] == VENDOR
        claude.requests.clear()
        claude.script = [
            "Dana wants the xylophone tuned for $40. Does Friday still work?",
            accept(),
        ]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello, Vendor.")
            assert "an AI assistant calling for Dana" in await listen(line)
            await say(line, "Yes.")
            await listen(line)
            await say(line, "Yes, forty dollars.")
            assert "go ahead with the order, for $40 in total" in await listen(line)
            claude.script = [("Thank you, goodbye.", ("end_call", {}))]
            await say(line, "Got it, order 12.")
            # The goodbye comes last, after our number, and only once.
            assert await listen(line) == "Thank you, "
            assert await listen(line) == "You can reach us at 6 0 2, 5 5 5, 0 1 9 9. Goodbye."
            assert await listen(line) == {"type": "end"}
        for fact in ("Total price: $40", "Ready: Friday", "Conditions: Cash only", "+16025550123"):
            assert fact in claude.requests[0]["system"]
        claude.script = [ORDERED]
        await post(call["StatusCallback"], CallStatus="completed")

        placed = (await results(client, request))["contacts"][-1]
        assert placed["outcome"] == "ordered"
        assert placed["order"] == {
            "approved_price": 40, "cancelled_at": None, "confirmation": "Order 12, under Dana",
            "ready_by": "Friday",
        }  # fmt: skip
        with pytest.raises(ToolError, match="already ordered"):
            await order(client, other)


@pytest.mark.parametrize("offer", [accept(45), accept(40, same_terms=False), accept(None)])
async def test_new_terms_are_never_accepted(server, connect, shops, twilio, claude, db, offer):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        await order(client, contact)
        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
            claude.script = [offer, "I will ask Dana about that."]
            await say(line, "It is different now.")
            assert await listen(line) == "I will ask Dana about that."
            assert "Not accepted" in json.dumps(claude.requests[-1]["messages"])
            # A model that insists is stopped.
            claude.script = [offer, offer]
            await say(line, "So?")
            assert await listen(line) == "I have to check that with Dana first."
            assert "Goodbye" in await listen(line)
            assert await listen(line) == {"type": "end"}
        claude.script = [{**ORDERED, "outcome": "changed", "price": 45, "confirmation": None}]
        await post(call["StatusCallback"], CallStatus="completed")
        [accepted] = db.execute(
            "select accepted_at from orders where contact_id = %s", [contact_of(call)]
        ).fetchone()
        assert accepted is None

        # The new terms are a quote the person can approve.
        changed = (await results(client, request))["contacts"][-1]
        assert (changed["outcome"], changed["quote"]["price"]) == ("changed", 45)
        await order(client, changed, 45)
        assert len(twilio.sent("Calls")) == 3


async def test_a_call_dropped_after_accepting_is_unclear(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        await order(client, contact)
        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
            claude.script = [accept()]
            await say(line, "Forty still works.")
            await listen(line)
            # Cancelling now cannot take the order back, so the call is still reviewed.
            stopped = await client.call_tool(
                "cancel_request", {"request_id": request["request_id"]}
            )
            assert "see if the order was placed" in stopped.content[0].text
            assert twilio.requests[-1][2] == {"Status": "completed"}
        claude.script = [{**ORDERED, "outcome": "no_answer", "confirmation": None}]
        await post(call["StatusCallback"], CallStatus="completed")
        assert (await results(client, request))["contacts"][-1]["outcome"] == "unclear"
        with pytest.raises(ToolError, match="may already have placed"):
            await order(client, contact)


async def test_an_order_is_allowed_after_two_calls_in_a_day(
    server, connect, shops, twilio, claude, midday, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    async with mcp(server, connect()) as client:
        await quoted(client, twilio, claude, shops["Listing"])
        _, [contact] = await quoted(client, twilio, claude, shops["Listing"])
        refused = await ask(client, shops["Listing"])
        assert "twice in 24 hours" in refused["not_contacted"][0]["reason"]
        assert (await order(client, contact))["business"] == "Listing"
        assert twilio.sent("Calls")[-1]["To"] == LISTING


async def test_old_quotes_expire(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        _, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        quote = contact["quote"]
        left = datetime.fromisoformat(quote["expires_at"]) - datetime.now(UTC)
        assert left.days == 6
        db.execute(
            "update quotes set created_at = now() - interval '8 days' where contact_id = %s",
            [quote["quote_id"]],
        )
        with pytest.raises(ToolError, match="more than 7 days old"):
            await order(client, contact)


async def test_past_requests_can_be_found(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        first, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        await order(client, contact)
        second = await ask(client, shops["Second"], needed_by="Friday")
        # Nobody told us how these calls ended.
        db.execute("update contacts set created_at = created_at - interval '7 minutes'")

        listed = await client.call_tool("list_requests")
        latest, oldest = listed.structured_content["result"]
        assert latest["request_id"] == second["request_id"]
        assert latest["needed_by"] == "Friday"
        assert latest["contacts"][0]["outcome"] == "failed"
        assert oldest["request_id"] == first["request_id"]
        assert [(c["price"], c["was_order"]) for c in oldest["contacts"]] == [
            (40, False), (None, True)
        ]  # fmt: skip
        listed = await stranger.call_tool("list_requests")
        assert listed.structured_content["result"] == []


async def test_what_cannot_be_ordered(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        _, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        with pytest.raises(ToolError, match="No such quote"):
            await order(stranger, contact)
        with pytest.raises(ToolError, match=r"quote is for \$40\."):
            await order(client, contact, 50)
        db.execute(
            "update contacts set is_rehearsal = false where id = %s",
            [contact["quote"]["quote_id"]],
        )
        with pytest.raises(ToolError, match="turned off"):
            await order(client, contact)
        _, [maybe] = await quoted(client, twilio, claude, shops["Second"], outcome="follow_up")
        with pytest.raises(ToolError, match="not an offer"):
            await order(client, maybe)
        db.execute("update contacts set is_rehearsal = true where not is_rehearsal")
        db.execute("delete from businesses where id = %s", [shops["Vendor"]])
        with pytest.raises(ToolError, match="no longer listed"):
            await order(client, contact)
        assert len(twilio.sent("Calls")) == 2


async def test_an_order_call_can_be_cancelled_while_it_rings(
    server, connect, shops, twilio, claude
):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        await order(client, contact)
        await client.call_tool("cancel_request", {"request_id": request["request_id"]})
        assert (await results(client, request))["contacts"][-1]["outcome"] == "cancelled"
        await order(client, contact)  # Nothing was ordered, so another try is fine.


async def missed(client, twilio, *shops):
    """Ask for quotes that nobody picks up for."""
    async for request, call in one_by_one(client, twilio, *shops):  # noqa: B007
        await post(call["StatusCallback"], CallStatus="no-answer")
    return request


async def make_due(db, server):
    """Let the time of every planned call come, and wake the service like the database does."""
    db.execute("update planned_calls set call_at = now() where closed_at is null")
    async with httpx.AsyncClient(timeout=30) as client:
        assert (await client.post(f"{server}/calls/due")).status_code == 204


async def test_a_missed_call_is_tried_once_more(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        status = await results(client, request)
        assert not status["all_finished"]
        [planned] = status["planned"]
        assert (planned["business"], planned["is_retry"], planned["is_order"]) == (
            "Vendor (demo)", True, False
        )  # fmt: skip
        assert status["contacts"][0]["next_step"] == (
            "Nobody picked up your phone. It rings once more by itself in about 5 minutes."
        )

        # Waking the service early changes nothing.
        async with httpx.AsyncClient() as anyone:
            await anyone.post(f"{server}/calls/due")
        assert len(twilio.sent("Calls")) == 1

        await make_due(db, server)
        await make_due(db, server)
        assert [call["To"] for call in twilio.sent("Calls")] == [VENDOR, VENDOR]
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        status = await results(client, request)
        assert status["all_finished"] and status["planned"] == []
        assert [c["outcome"] for c in status["contacts"]] == ["no_answer", "no_answer"]


async def test_voicemail_is_tried_again_but_a_person_who_hung_up_is_not(
    server, connect, shops, twilio, claude
):
    async with mcp(server, connect()) as client:
        both = shops["Vendor"], shops["Second"]
        async for request, call in one_by_one(client, twilio, *both):  # noqa: B007
            async with on_the_phone(contact_of(call)) as line:
                await say(line, "Hello.")
                await listen(line)
            outcome = "voicemail" if call["To"] == VENDOR else "no_answer"
            claude.script = [{**REVIEW, "outcome": outcome, "price": None}]
            await post(call["StatusCallback"], CallStatus="completed")
        status = await results(client, request)
        assert [planned["business"] for planned in status["planned"]] == ["Vendor (demo)"]


async def test_planned_calls_can_be_cancelled(server, connect, shops, twilio, db):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        request = await missed(client, twilio, shops["Vendor"])
        with pytest.raises(ToolError, match="No such request"):
            await results(stranger, request)
        stopped = await client.call_tool("cancel_request", {"request_id": request["request_id"]})
        assert "1 planned call" in stopped.content[0].text
        await make_due(db, server)
        assert len(twilio.sent("Calls")) == 1
        assert (await results(client, request))["planned"] == []
        # Nobody is waiting for this quote anymore.
        back = await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA9")
        assert "ConversationRelay" not in back.text


async def test_deleting_an_account_ends_its_retries_and_callbacks(
    server, connect, shops, twilio, db
):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
    db.execute(
        "delete from auth.users where id = (select user_id from requests where id = %s)",
        [request["request_id"]],
    )
    await make_due(db, server)
    assert len(twilio.sent("Calls")) == 1
    back = await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA9")
    assert "ConversationRelay" not in back.text


async def test_a_planned_call_that_is_no_longer_allowed(server, connect, shops, twilio, db):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        db.execute("insert into phone_numbers (number, blocked_at) values (%s, now())", [VENDOR])
        await make_due(db, server)
        status = await results(client, request)
        assert status["all_finished"]
        [refused] = status["not_contacted"]
        assert "asked not to be contacted" in refused["reason"]
        assert len(twilio.sent("Calls")) == 1


async def test_a_closed_business_is_called_when_it_opens(
    server, connect, shops, twilio, claude, midday, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    set_local_hour(db, 21)
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Listing"])
        assert request["contacting"] == request["not_contacted"] == []
        assert [planned["business"] for planned in request["planned"]] == ["Listing"]
        assert twilio.sent("Calls") == []
        [hour, wait] = db.execute(
            """
            select extract(hour from call_at at time zone time_zone), call_at - now()
            from planned_calls, metros where slug = 'phoenix' and closed_at is null
            """
        ).fetchone()
        assert hour == 10 and wait.total_seconds() < 24 * 3600
        assert not (await results(client, request))["all_finished"]

        set_local_hour(db, 12)
        await make_due(db, server)
        assert [call["To"] for call in twilio.sent("Calls")] == [LISTING]

        # Switched off again, so nothing planned for a real business goes out.
        await post(twilio.sent("Calls")[0]["StatusCallback"], CallStatus="busy")
        monkeypatch.setattr(settings, "contact_real_businesses", False)
        await make_due(db, server)
        assert len(twilio.sent("Calls")) == 1
        assert "turned off" in (await results(client, request))["not_contacted"][0]["reason"]


async def test_an_order_waits_until_the_business_opens(
    server, connect, shops, twilio, claude, midday, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Listing"])
        set_local_hour(db, 21)
        assert (await order(client, contact))["call_at"]
        # Asking again replaces the first, so it is placed once.
        await order(client, contact)
        [planned] = (await results(client, request))["planned"]
        assert planned["is_order"] and not planned["is_retry"]
        assert len(twilio.sent("Calls")) == 1

        set_local_hour(db, 12)
        await make_due(db, server)
        assert len(twilio.sent("Calls")) == 2
        [approved] = db.execute(
            "select approved_price from orders where contact_id = %s",
            [contact_of(twilio.sent("Calls")[-1])],
        ).fetchone()
        assert approved == 40


async def test_a_mobile_is_refused_even_when_closed(
    server, connect, shops, twilio, midday, db, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    twilio.line_type = "mobile"
    set_local_hour(db, 21)
    async with mcp(server, connect()) as client:
        refused = await ask(client, shops["Listing"])
        assert refused["planned"] == []
        assert "business landlines" in refused["not_contacted"][0]["reason"]


@pytest.mark.parametrize(
    ("local", "expected"),
    [("08:30", "10:00"), ("12:15", "12:15"), ("19:59", "19:59"), ("20:30", "1 day 10:00")],
)
def test_the_hours_for_planned_calls(shops, db, local, expected):
    [matches] = db.execute(
        """
        select next_call_time(%s, (date '2027-01-05' + %s::interval) at time zone 'America/Phoenix')
          = (date '2027-01-05' + %s::interval) at time zone 'America/Phoenix'
        """,
        [shops["Vendor"], local, expected],
    ).fetchone()
    assert matches


async def test_the_database_wakes_the_service_only_for_due_calls(
    server, connect, shops, twilio, db
):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"], shops["Second"])

        def woken():
            with db.transaction(force_rollback=True):
                db.execute("select wake_for_planned_calls()")
                return db.execute("select url from net.http_request_queue").fetchall()

        assert woken() == []
        db.execute("update planned_calls set call_at = now()")
        # Once for both calls.
        assert woken() == [(f"{server}/calls/due",)]
        db.execute("update planned_calls set call_at = now() - interval '4 hours'")
        db.execute("select wake_for_planned_calls()")
        reasons = [r["reason"] for r in (await results(client, request))["not_contacted"]]
        assert reasons == ["This call could not be made in time."] * 2


async def test_a_missed_order_call_is_tried_again(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        request, [contact, other] = await quoted(
            client, twilio, claude, shops["Vendor"], shops["Second"]
        )
        await order(client, contact)
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        [planned] = (await results(client, request))["planned"]
        assert planned["is_order"]
        assert (await results(client, request))["contacts"][-1]["next_step"] == (
            "Nothing was ordered yet. Nobody picked up your phone. It rings once more by itself in "
            "about 5 minutes."
        )

        # Ordering elsewhere replaces it, so nothing is bought twice.
        await order(client, other)
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        [planned] = (await results(client, request))["planned"]
        assert planned["business"] == "Second (demo)"
        await make_due(db, server)
        call = twilio.sent("Calls")[-1]
        assert call["To"] == SECOND
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello, Second.")
            assert "an order for a tuned xylophone" in await listen(line)
            claude.script = [accept()]
            await say(line, "Forty still works.")
            assert "go ahead with the order, for $40" in await listen(line)


async def test_a_business_calls_back_and_finishes_the_quote(
    server, connect, shops, twilio, claude, db
):
    async with mcp(server, connect()) as client:
        request = await missed(client, twilio, shops["Vendor"])
        twiml = (await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA7")).text
        assert "ConversationRelay" in twiml and 'dtmfDetection="true"' in twiml
        [(_, path, follow)] = twilio.requests[-1:]
        assert path.endswith("/Calls/CA7.json") and follow["TimeLimit"] == phone.MAX_CALL_SECONDS
        contact = contact_of({"Url": follow["StatusCallback"]})
        assert f'value="{contact}"' in twiml

        async with on_the_phone(contact) as line:
            # They called, so the agent speaks first.
            introduction = await listen(line)
            assert "an AI assistant calling for Dana" in introduction
            assert "being transcribed" in introduction and "press 1" in introduction
            assert "a quote for a tuned xylophone" in introduction
            claude.script = [("Thank you.", ("end_call", {}))]
            await say(line, "Forty dollars, ready Friday.")
            assert await listen(line) == "Thank you."
            assert "calling you back" in claude.requests[-1]["system"]
            assert "Goodbye" in await listen(line)
            assert await listen(line) == {"type": "end"}
        ended = await post(f"{server}/twilio/voice/relay-ended?contact={contact}", CallSid="CA7")
        assert "<Hangup" in ended.text
        claude.script = [REVIEW]
        await post(follow["StatusCallback"], CallStatus="completed")

        status = await results(client, request)
        # The next try is no longer needed.
        assert status["all_finished"] and status["planned"] == []
        assert [(c["outcome"], c["they_called"]) for c in status["contacts"]] == [
            ("no_answer", False), ("quoted", True)
        ]  # fmt: skip

        # Calling once more to change something, the agent knows what they said.
        await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA8")
        contact = contact_of({"Url": twilio.requests[-1][2]["StatusCallback"]})
        async with on_the_phone(contact) as line:
            await listen(line)
            claude.script = ["What has changed?"]
            await say(line, "It is about the xylophone.")
            await listen(line)
        assert REVIEW["summary"] in claude.requests[-1]["system"]


async def test_an_order_is_finished_when_the_business_calls_back(
    server, connect, shops, twilio, claude
):
    async with mcp(server, connect()) as client:
        request, [contact] = await quoted(client, twilio, claude, shops["Vendor"])
        await order(client, contact)
        await post(twilio.sent("Calls")[-1]["StatusCallback"], CallStatus="no-answer")
        await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA7")
        back = twilio.requests[-1][2]["StatusCallback"]
        async with on_the_phone(contact_of({"Url": back})) as line:
            assert "an order for a tuned xylophone" in await listen(line)
            claude.script = [accept()]
            await say(line, "Yes, forty is fine.")
            assert "go ahead with the order" in await listen(line)
        claude.script = [ORDERED]
        await post(back, CallStatus="completed")
        status = await results(client, request)
        assert status["contacts"][-1]["outcome"] == "ordered" and status["planned"] == []
        # Nothing is left to finish.
        menu = await post(f"{server}/twilio/voice/inbound", From=VENDOR, CallSid="CA8")
        assert "press 1" in menu.text and "ConversationRelay" not in menu.text


async def test_pressing_1_during_a_callback(
    server, connect, shops, twilio, claude, midday, monkeypatch
):
    monkeypatch.setattr(settings, "contact_real_businesses", True)
    async with mcp(server, connect()) as client:
        await missed(client, twilio, shops["Listing"])
        await post(f"{server}/twilio/voice/inbound", From=LISTING, CallSid="CA7")
        contact = contact_of({"Url": twilio.requests[-1][2]["StatusCallback"]})
        async with on_the_phone(contact) as line:
            await listen(line)
            await send(line, "dtmf", digit="1")
            assert "will not contact this number again" in await listen(line)
            assert "Goodbye" in await listen(line)
            assert await listen(line) == {"type": "end"}
        refused = await ask(client, shops["Listing"])
        assert "asked not to be contacted" in refused["not_contacted"][0]["reason"]


async def test_strangers_and_repeat_callers_hear_the_menu(server, connect, shops, twilio, db):
    async with mcp(server, connect()) as client:
        await missed(client, twilio, shops["Vendor"])

        async def reaches_the_agent(number):
            answer = await post(f"{server}/twilio/voice/inbound", From=number, CallSid="CA7")
            db.execute("update contacts set status = 'finished', outcome = 'failed', "
                       "twilio_sid = null where status = 'queued'")  # fmt: skip
            return "ConversationRelay" in answer.text

        assert not await reaches_the_agent(SECOND)
        assert not await reaches_the_agent("anonymous")
        assert [await reaches_the_agent(VENDOR) for _ in range(4)] == [True, True, True, False]


def test_approval_page_says_it_can_contact_businesses(server):
    page = httpx.get(f"{server}/oauth/consent").text
    assert "calls <strong>your own phone</strong>" in page and "{{" not in page


def test_without_keys_nothing_can_be_contacted():
    code = """
import asyncio, offline_commerce.app as a
from offline_commerce.mcp_server import mcp
print([t.name for t in asyncio.run(mcp.list_tools(run_middleware=False))])
print("cannot contact" in mcp.instructions, "cannot contact" in a.ACCOUNT_PAGE)
print(any("twilio" in getattr(r, "path", "") for r in a.app.routes))
"""
    environment = {**os.environ, "TWILIO_AUTH_TOKEN": ""}
    output = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=environment, check=True
    ).stdout
    assert "search_businesses" in output and "request_quotes" not in output
    assert output.splitlines()[1:] == ["True True", "False"]


GREETING = "Your call has been forwarded to voicemail."


async def nothing_said(line, seconds):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(listen(line), seconds)


async def test_voicemail_gets_the_whole_message_after_the_greeting(
    server, connect, shops, twilio, claude, monkeypatch
):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"], needed_by="Friday")
        [first] = twilio.sent("Calls")
        # Twilio hears the tone.
        async with on_the_phone(contact_of(first)) as line:
            await say(line, GREETING)
            await say(line, "The person you're trying to reach is not available.")
            await nothing_said(line, 1.5)
            await post(first["AsyncAmdStatusCallback"], AnsweredBy="machine_end_beep", CallSid="CA")
            message = await asyncio.wait_for(listen(line), 5)
            for part in ("for Dana", "a quote for a tuned xylophone, for Friday", "press 1"):
                assert part in message
            assert message.count("6 0 2, 5 5 5, 0 1 9 9") == 2
            assert await listen(line) == {"type": "end"}
        await post(first["StatusCallback"], CallStatus="completed")
        # It does not, so the greeting is over when it stays quiet.
        await ask_another(client, request, shops["Second"])
        second = twilio.sent("Calls")[-1]
        monkeypatch.setattr(voice, "GREETING_PAUSE", 0.5)
        async with on_the_phone(contact_of(second)) as line:
            await say(line, GREETING)
            assert "Please call us back" in await asyncio.wait_for(listen(line), 3)
            assert await listen(line) == {"type": "end"}
        await post(second["StatusCallback"], CallStatus="completed")
        status = await results(client, request)
        assert [c["outcome"] for c in status["contacts"]] == ["voicemail"] * 2
        assert len(status["planned"]) == 2
    assert claude.requests == []


async def test_a_person_is_never_taken_for_voicemail(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client:
        request = await ask(client, shops["Vendor"])
        [call] = twilio.sent("Calls")
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
            claude.script = ["What would it cost?", "Thank you."]
            await say(line, "Yes, this is Vendor.")
            await listen(line)
            await post(call["AsyncAmdStatusCallback"], AnsweredBy="machine_end_beep", CallSid="CA")
            await say(line, "Forty dollars.")
            assert await listen(line) == "Thank you."
        assert {"Status": "completed"} not in [data for *_, data in twilio.requests]
        claude.script = [REVIEW]
        await post(call["StatusCallback"], CallStatus="completed")
        assert (await results(client, request))["contacts"][0]["outcome"] == "quoted"


async def test_the_agent_hears_people_out(server, connect, shops, twilio, claude, db):
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
    contact = contact_of(twilio.sent("Calls")[0])
    async with on_the_phone(contact) as line:
        await say(line, "Hello.")
        await listen(line)
        # Half a sentence gets no response until the rest is there.
        claude.script = ["Is tax included?"]
        await say(line, "It's 65 dollars, and it's")
        await say(
            line,
            "it should it should be it should be ready Saturday, the "
            "it should be ready Saturday, the 9th.",
        )
        assert await listen(line) == "Is tax included?"
        assert len(claude.requests) == 1
        heard = [m["content"][0]["text"] for m in claude.requests[0]["messages"][-2:]]
        assert heard == ["It's 65 dollars, and it's", "it should be ready Saturday, the 9th."]

        # They talk over the start of an answer, so it was never said.
        await send(line, "interrupt", utteranceUntilInterrupt="", durationUntilInterruptMs=0)
        claude.script = ["Is there a deposit?"]
        await say(line, "With tax.")
        await listen(line)
        assert "Is tax included?" not in json.dumps(claude.requests[-1]["messages"])

        # The rest never comes, so the agent answers what it has.
        claude.script = ["How is it paid?"]
        await say(line, "Yes, we need half")
        assert await asyncio.wait_for(listen(line), 5) == "How is it paid?"
    lines = db.execute("select body from messages where contact_id = %s", [contact]).fetchall()
    assert not any("interrupted" in body or "tax included" in body for [body] in lines)


@pytest.mark.parametrize(
    ("heard", "meant"),
    [
        ("I can I can help you with that.", "I can help you with that."),
        ("We open at 9 and we open at 10 on Sunday.", "We open at 9 and we open at 10 on Sunday."),
        ("No no no no.", "No no no no."),
        ("Yes.", "Yes."),
    ],
)
def test_undoing_repeats(heard, meant):
    assert voice.without_repeats(heard) == meant


VANILLA = {
    **REVIEW,
    "summary": "They only have vanilla, for $65.",
    "price": 65,
    "ready_by": "Saturday, January 9 at 10 AM",
    "conditions": "Half up front by Zelle",
    "deposit": "Half up front",
    "offered_instead": "vanilla cake for 12",
    "customer_steps": ["Send $32.50 by Zelle to the number we called", "Text them the receipt"],
}


async def test_another_offer_can_be_ordered_right_away(server, connect, shops, twilio, claude):
    """What Nicolas tried on December 28: chocolate was asked for, and the shop has vanilla."""
    async with mcp(server, connect()) as client:
        # Even if the review says that what was asked for is unavailable.
        request, [contact] = await quoted(
            client, twilio, claude, shops["Vendor"], **{**VANILLA, "outcome": "unavailable"}
        )
        assert contact["outcome"] == "quoted"
        assert contact["quote"]["offered_instead"] == "vanilla cake for 12"
        assert contact["quote"]["customer_steps"] == VANILLA["customer_steps"]
        step = contact["next_step"]
        assert "vanilla cake for 12 instead of what you asked for" in step
        assert "a demo" in step and step.index("1. Send $32.50") < step.index("order it at $65")
        comparison = (await results(client, request))["comparison"]
        assert "not exactly what you asked for" in comparison["suggestion"]
        card = await client.call_tool("watch_request", {"request_id": request["request_id"]})
        [shown] = card.structured_content["calls"]
        assert shown["quote"]["offered_instead"] == "vanilla cake for 12"
        assert shown["quote"]["customer_steps"] == VANILLA["customer_steps"] and shown["can_order"]

        await order(client, contact, 65)
        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            assert "an order for vanilla cake for 12" in await listen(line)
            claude.script = ["Does that still work?"]
            await say(line, "Yes.")
            await listen(line)
        system = claude.requests[-1]["system"]
        assert "Wants: vanilla cake for 12\n" in system
        assert "Send $32.50 by Zelle" in system
        claude.script = [{**ORDERED, **VANILLA, "outcome": "ordered"}]
        await post(call["StatusCallback"], CallStatus="completed")
        placed = (await results(client, request))["contacts"][-1]
        assert placed["next_step"].startswith("The demo order is placed.")
        assert "2. Text them the receipt." in placed["next_step"]


async def test_the_agent_remembers_what_a_shop_said(server, connect, shops, twilio, claude):
    async with mcp(server, connect()) as client, mcp(server, connect()) as stranger:
        request = await ask(client, shops["Vendor"])
        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            await listen(line)
            claude.script = ["Thank you."]
            await say(line, "We only have vanilla, and ask for Maria.")
            await listen(line)
        claude.script = [VANILLA]
        await post(call["StatusCallback"], CallStatus="completed")

        # A new request to the same shop, so nothing but the shop connects the two.
        await ask(client, shops["Vendor"], item="a vanilla cake")
        call = twilio.sent("Calls")[-1]
        async with on_the_phone(contact_of(call)) as line:
            await say(line, "Hello.")
            introduction = await listen(line)
            assert "an AI assistant calling for Dana again" in introduction
            assert "being transcribed" in introduction
            assert "We spoke with Vendor before" in introduction
            claude.script = ["You told me vanilla for $65. Does that still work?"]
            await say(line, "Yes, we spoke a couple of minutes ago.")
            await listen(line)
        system = claude.requests[-1]["system"]
        for fact in ("We asked for: a tuned xylophone", "Price: $65", "ask for Maria",
                     "Ready: Saturday, January 9 at 10 AM"):  # fmt: skip
            assert fact in system
        claude.script = [REVIEW]
        await post(call["StatusCallback"], CallStatus="completed")
        # The review can tell what "the same as before" means.
        assert "ask for Maria" in json.dumps(claude.requests[-1]["messages"])
        assert (await results(client, request))["all_finished"]

        # Another customer's calls are none of this one's business, nor is another shop's.
        for someone, shop in ((stranger, "Vendor"), (client, "Second")):
            await ask(someone, shops[shop])
            call = twilio.sent("Calls")[-1]
            async with on_the_phone(contact_of(call)) as line:
                await say(line, "Hello.")
                assert "before" not in await listen(line)
                claude.script = ["What would it cost?"]
                await say(line, "Yes.")
                await listen(line)
            assert "Maria" not in claude.requests[-1]["system"]
            claude.script = [REVIEW]
            await post(call["StatusCallback"], CallStatus="completed")


@pytest.mark.parametrize(
    ("said", "asks"),
    [
        ("It will be ready at 10. And then 10 0.5 by cell to this number.", True),
        ("Half up front, by sale.", True),
        ("We take sell for the deposit.", True),
        ("The deposit is $20 by Zelle, not by cell.", False),
        ("It is $40, and you can reach me by cell phone.", False),
        ("We have a sale, so it is half price.", False),
        ("Text me by cell.", False),
    ],
)
async def test_a_misheard_zelle_is_asked_about(server, connect, shops, twilio, claude, said, asks):
    async with mcp(server, connect()) as client:
        await ask(client, shops["Vendor"])
        async with on_the_phone(contact_of(twilio.sent("Calls")[-1])) as line:
            await say(line, "Hello.")
            await listen(line)
            claude.script = ["Thank you."]
            await say(line, said)
            first = await listen(line)
            assert first == (ASK_ZELLE if asks else "Thank you.")
            if asks:
                # Once is enough, whatever the transcription makes of the answer.
                await say(line, "Yes, pay by cell.")
                assert await listen(line) == "Thank you."
                assert ASK_ZELLE in json.dumps(claude.requests[-1]["messages"])
