"""One web service: the MCP server, plus the pages people see when they connect."""

import json
from html import escape
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from offline_commerce import account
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
if settings.contact_real_businesses and settings.can_contact:
    PREVIEW = ""
elif settings.can_contact:
    PREVIEW = (
        "Ringaround is a preview. Search covers real shops, but every call goes to our own test"
        " phone for now, so no real shop is called and no real order is placed."
    )
else:
    PREVIEW = "Ringaround is a preview. It can search for shops, and calling is turned off for now."
SUPPORT = (
    "<p>To ask about, correct or delete what we hold about you, email"
    f' <a href="mailto:{escape(settings.support_email)}">{escape(settings.support_email)}</a>.</p>'
    if settings.support_email
    else ""
)


def read_page(name: str, **parts: str) -> str:
    """A page from the static folder, with its {{parts}} filled in."""
    page = (STATIC / name).read_text()
    for part, html in parts.items():
        page = page.replace("{{" + part + "}}", html)
    return page


BAKERY = read_page("bakery.html")
STREET = read_page("street.html", bakery=BAKERY)
HOME_PAGE = read_page(
    "home.html",
    street=STREET,
    bakery=BAKERY,
    preview=f'<p class="preview">{PREVIEW}</p>' if PREVIEW else "",
)
PRIVACY_PAGE = read_page("privacy.html", support=SUPPORT)
ACCOUNT_PAGE = read_page("account.html", street=STREET, contact_terms=CONTACT_TERMS)
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
        f"connect-src 'self' {settings.supabase_url}; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.get("/")
def home_page() -> HTMLResponse:
    """What Ringaround does, for someone who has never seen it."""
    return HTMLResponse(HOME_PAGE, headers=SECURITY_HEADERS)


@app.get("/privacy")
def privacy_page() -> HTMLResponse:
    return HTMLResponse(PRIVACY_PAGE, headers=SECURITY_HEADERS)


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


# Before the mounts below, because the last one answers every path.
app.include_router(account.router)
if settings.can_contact:
    app.include_router(voice.router)
    app.include_router(later.router)

app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/", mcp_app)
