"""Everything we ask of Twilio, and proof that a request came from it."""

from functools import cache
from urllib.parse import urlencode

from fastapi import HTTPException, Request, WebSocket
from starlette.datastructures import FormData
from twilio.http.async_http_client import AsyncTwilioHttpClient
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from offline_commerce.agent import store
from offline_commerce.config import settings

RING_SECONDS = 30
MAX_CALL_SECONDS = 240


def make_http_client() -> AsyncTwilioHttpClient:
    # Unpooled, because a pooled session belongs to the event loop that opened it.
    return AsyncTwilioHttpClient(pool_connections=False, timeout=10)


def twilio() -> Client:
    return Client(
        settings.twilio_account_sid,
        settings.twilio_auth_token.get_secret_value(),
        http_client=make_http_client(),
    )


@cache
def validator() -> RequestValidator:
    return RequestValidator(settings.twilio_auth_token.get_secret_value())


def webhook(path: str, **params: str) -> str:
    return f"{settings.public_url}{path}" + (f"?{urlencode(params)}" if params else "")


def _requested_url(connection: Request | WebSocket) -> str:
    # Twilio signs the public address, which a proxy hides from us.
    query = connection.url.query
    return f"{settings.public_url}{connection.url.path}" + (f"?{query}" if query else "")


async def signed_form(request: Request) -> FormData:
    """The posted form, once its signature shows that Twilio sent it."""
    form = await request.form()
    signature = request.headers.get("x-twilio-signature", "")
    if not validator().validate(_requested_url(request), dict(form), signature):
        raise HTTPException(403, "Not signed by Twilio")
    return form


def is_signed_websocket(websocket: WebSocket) -> bool:
    signature = websocket.headers.get("x-twilio-signature", "")
    url = _requested_url(websocket)
    # Twilio's docs do not say which scheme it signs, and either one proves the sender.
    return any(
        validator().validate(candidate, {}, signature)
        for candidate in (url.replace("http", "ws", 1), url)
    )


async def place_call(contact_id: str, to: str) -> str:
    call = await twilio().calls.create_async(
        to=to,
        from_=settings.twilio_phone_number,
        url=webhook("/twilio/voice/answer", contact=contact_id),
        status_callback=webhook("/twilio/voice/status", contact=contact_id),
        timeout=RING_SECONDS,
        time_limit=MAX_CALL_SECONDS,
        # In the background, so whoever answers is not met with silence.
        machine_detection="DetectMessageEnd",
        async_amd="true",
        async_amd_status_callback=webhook("/twilio/voice/machine", contact=contact_id),
    )
    return call.sid


async def follow_call(call_sid: str, contact_id: str) -> None:
    """Give a call that came in the time limit and the updates of a call we place."""
    await (
        twilio()
        .calls(call_sid)
        .update_async(
            time_limit=MAX_CALL_SECONDS,
            status_callback=webhook("/twilio/voice/status", contact=contact_id),
        )
    )


async def hang_up(call_sid: str) -> None:
    await twilio().calls(call_sid).update_async(status="completed")


async def country_of(number: str) -> str | None:
    """Such as US. Numbers that start with +1 can be in other countries, where calls cost more."""
    return (await twilio().lookups.v2.phone_numbers(number).fetch_async()).country_code


async def learn_line_type(number: str) -> None:
    """Look up whether a number is a landline, once."""
    known = await store.request("GET", "/phone_numbers", params={"number": f"eq.{number}"})
    if known and known[0]["line_type"]:
        return
    found = await (
        twilio().lookups.v2.phone_numbers(number).fetch_async(fields="line_type_intelligence")
    )
    line_type = (found.line_type_intelligence or {}).get("type")
    await store.remember_number(number, line_type=line_type)
