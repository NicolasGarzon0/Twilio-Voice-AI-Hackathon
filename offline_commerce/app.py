"""One web service: the MCP server, plus the pages people see when they connect."""

import json
from html import escape
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from offline_commerce.agent import later, voice
from offline_commerce.config import settings
from offline_commerce.mcp_server import mcp

STATIC = Path(__file__).parent / "static"

# Stateless, because consecutive requests can land on different instances.
mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)

app = FastAPI(lifespan=mcp_app.lifespan, docs_url=None, redoc_url=None, openapi_url=None)

CONTACT_TERMS = (
    "<p>When you ask it to, it can call businesses you pick. An AI assistant asks them"
    " for a quote and shares your first name and your request. It places an order only after"
    " you approve that quote, and gives the business your phone number only if you agree. It"
    " cannot pay for anything.</p>"
    if settings.can_contact
    else "<p>It cannot contact a business or spend money.</p>"
)
ACCOUNT_PAGE = (STATIC / "account.html").read_text().replace("{{contact-terms}}", CONTACT_TERMS)
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
        f"connect-src {settings.supabase_url}; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.get("/")
@app.get("/account")
@app.get("/oauth/consent")
def account_page() -> HTMLResponse:
    """Sign up, sign in and approve Claude. The page adapts to where the person is."""
    config = json.dumps(
        {
            "supabaseUrl": settings.supabase_url,
            "supabaseKey": settings.supabase_publishable_key,
            "mcpUrl": f"{settings.public_url}/mcp",
        }
    )
    return HTMLResponse(
        ACCOUNT_PAGE.replace("{{config}}", escape(config)), headers=SECURITY_HEADERS
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


if settings.can_contact:
    # Before the mounts below, because the last one answers every path.
    app.include_router(voice.router)
    app.include_router(later.router)

app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/", mcp_app)
