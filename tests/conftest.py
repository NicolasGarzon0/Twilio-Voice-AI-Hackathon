"""Tests run against a real local Supabase. Start it first with `supabase start`."""

import base64
import hashlib
import json
import os
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import psycopg
import pytest

PORT = 8765
REDIRECT = "https://claude.example/api/mcp/auth_callback"

status = json.loads(
    subprocess.run(
        ["supabase", "status", "--output", "json"],
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL,
    ).stdout
)  # fmt: skip
# Set before the app is imported, so the tests never read a developer's .env.
os.environ["PUBLIC_URL"] = f"http://127.0.0.1:{PORT}"
os.environ["SUPABASE_URL"] = status["API_URL"]
os.environ["SUPABASE_PUBLISHABLE_KEY"] = status["PUBLISHABLE_KEY"]
os.environ["SUPABASE_SECRET_KEY"] = status["SECRET_KEY"]
# Stand-ins. Nothing in the tests reaches Twilio or Claude.
os.environ["ANTHROPIC_API_KEY"] = "test"
os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:8766"
os.environ["TWILIO_ACCOUNT_SID"] = "ACtest"
os.environ["TWILIO_AUTH_TOKEN"] = "test-token"
os.environ["TWILIO_PHONE_NUMBER"] = "+16025550199"
os.environ["CONTACT_REAL_BUSINESSES"] = "false"


@pytest.fixture
def db():
    """A database connection whose changes are committed, so the API can see them."""
    with psycopg.connect(status["DB_URL"], autocommit=True) as conn:
        yield conn


@pytest.fixture(scope="session")
def server() -> str:
    import uvicorn

    from offline_commerce.app import app

    running = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="warning"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        assert thread.is_alive(), "The server failed to start"
        time.sleep(0.05)
    yield os.environ["PUBLIC_URL"]
    running.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="session", autouse=True)
def claude_server():
    """The stand-in for Claude, which every test file shares."""
    from test_agent import ClaudeHandler

    stub = ThreadingHTTPServer(("127.0.0.1", 8766), ClaudeHandler)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    yield
    stub.shutdown()


@pytest.fixture
def connect() -> Callable[..., str]:
    """Sign someone up and connect Claude, returning the access token Claude receives."""
    auth = httpx.Client(
        base_url=f"{status['API_URL']}/auth/v1", headers={"apikey": status["PUBLISHABLE_KEY"]}
    )
    rest = httpx.Client(
        base_url=f"{status['API_URL']}/rest/v1", headers={"apikey": status["PUBLISHABLE_KEY"]}
    )

    def run(metro_slug: str | None = "phoenix") -> str:
        email = f"{secrets.token_hex(8)}@example.com"
        signup = auth.post("/signup", json={"email": email, "password": secrets.token_hex(8)})
        signup.raise_for_status()
        account = signup.json()
        as_user = {"Authorization": f"Bearer {account['access_token']}"}
        if metro_slug:
            rest.post(
                "/profiles",
                headers=as_user,
                json={
                    "id": account["user"]["id"],
                    "full_name": "Dana Test",
                    "phone": "+16025550100",
                    "metro_slug": metro_slug,
                },
            ).raise_for_status()

        client = auth.post(
            "/oauth/clients/register",
            json={
                "client_name": "Claude",
                "redirect_uris": [REDIRECT],
                "token_endpoint_auth_method": "none",
            },
        ).json()
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        started = auth.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "email",
            },
        )
        consent_page = urlparse(started.headers["location"])
        assert consent_page.path == "/oauth/consent"
        [authorization] = parse_qs(consent_page.query)["authorization_id"]
        auth.get(f"/oauth/authorizations/{authorization}", headers=as_user).raise_for_status()
        approved = auth.post(
            f"/oauth/authorizations/{authorization}/consent",
            headers=as_user,
            json={"action": "approve"},
        )
        approved.raise_for_status()
        [code] = parse_qs(urlparse(approved.json()["redirect_url"]).query)["code"]
        token = auth.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client["client_id"],
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        token.raise_for_status()
        return token.json()["access_token"]

    return run
