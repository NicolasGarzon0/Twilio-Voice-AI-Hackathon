"""The tools Claude sees."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.supabase import SupabaseProvider
from pydantic import BaseModel, Field

from offline_commerce import database
from offline_commerce.agent.brief import shown_name
from offline_commerce.agent.card import tools
from offline_commerce.agent.tools import demo_note, titled
from offline_commerce.config import settings

INSTRUCTIONS = """\
Finds local businesses near the user, including ones that only take orders by
phone. The user picked their metro area when they signed up, so search
without asking where they live. Pass a city only when they name one.

Listings give a category and contact details, not products, prices or stock.
Present results as likely matches and never state a price or availability.
Verified listings rank higher. Say so when a listing is not verified: it may have
closed, moved or changed its name.
"""
CONTACTING = """\
To get a price, offer to contact the one business the user picks. Ask for any missing
details, date and budget, agree on who to contact and what to ask, then call
request_quotes, and get_request for results. One business is called at a time. Only when
the user asks for another one, call ask_another_business with the same request. Compare
the offers side by side, name the suggested one, and offer the next step of every call.
When a business asked the user to do something, such as sending a deposit, tell them that
first. When it offers something else than was asked for, say so, and order that offer if
the user wants it. When they already accepted it during the call (customer_answers),
offer to order it.
To buy, show the user one exact quote, get a clear yes to ordering it, then call
place_order, and get_request for the confirmation. The user pays the business
directly, so tell them about any deposit. After an order, use follow_up_order when the
user wants to change it or cancel it. When they ask if it is ready, say what the business
last told us and when, that this is not live, and offer to call and check, which is
follow_up_order too. Never answer only from the saved time. For something the user asked
for before, use list_requests.
"""
DEMO = """\
Ringaround is in DEMO MODE. This overrides everything else here and in the tools.
The listings are real unless is_made_up is true, but no real business is ever called. Every
call rings the user's own phone, and the user plays the business, making up the price and
the ready time.
- When a search returns a business with is_made_up true, suggest that one first and offer to
  call it, unless the user named another. Say that it is made up for the demo. It needs no
  verified_at or distance, so never pass it over for a verified or closer one.
- Say this before the first call. On that call a voice asks them to press 1.
- Keep "(demo)" after a business's name, and call results demo quotes and demo orders.
- Never give or look up the phone number, email or address of a real business so the user
  can contact it, and never suggest calling, visiting, paying or sending anything to one.
  It knows nothing about the request. If a call fails, offer to ring the user's phone again
  or to pick another business. If they want to buy for real, say the demo cannot do that.
"""
NOT_CONTACTING = """\
This server cannot contact a business yet. Offer the user the phone number
or website instead.
"""

# Claude would otherwise hold a request open to hear about tool changes. Ours never change
# while running, and Vercel bills each of those requests for its full 300 seconds.
fastmcp.settings.enable_subscriptions_listen = False

mcp = FastMCP(
    titled("Ringaround"),
    instructions=(DEMO if settings.is_demo else "")
    + INSTRUCTIONS
    + (CONTACTING if settings.can_contact else NOT_CONTACTING),
    auth=SupabaseProvider(project_url=settings.supabase_url, base_url=settings.public_url),
)

if settings.can_contact:
    mcp.mount(tools)

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}


class Profile(BaseModel):
    full_name: str
    metro: str


class Business(BaseModel):
    id: UUID
    name: str
    category: str
    address: str | None = Field(description="Left out in the demo, like phones and emails")
    city: str
    distance_miles: float | None = Field(
        description="From the center of the city, when the search named one"
    )
    phones: list[str] = Field(description="Left out in the demo, like emails")
    emails: list[str]
    websites: list[str]
    is_chain: bool
    confidence: float = Field(description="0 to 1: how sure the source is that this place exists")
    verified_at: datetime | None = Field(
        default=None,
        description=(
            "When the business's own website last confirmed its name with its phone or address."
            " Null means not confirmed"
        ),
    )
    is_made_up: bool = Field(
        default=False,
        description="True for a business invented for the demo, so it needs no confirmation",
    )


class SearchResults(BaseModel):
    searched: str
    suggest_first: str | None = Field(
        default=None, description="Set in the demo: the business to suggest, and why"
    )
    total_matches: int
    businesses: list[Business]


async def fetch_cities() -> list[dict]:
    return await database.request("GET", "/cities", params={"select": "slug,name", "order": "name"})


async def fetch_profile() -> dict:
    rows = await database.request(
        "GET",
        "/profiles",
        params={
            "id": f"eq.{database.user_id()}",
            "select": "full_name,metros(name)",
        },
    )
    if not rows:
        raise ToolError(f"No profile yet. Finish signing up at {settings.public_url}/account")
    return rows[0]


async def find_city(name: str) -> dict:
    cities = await fetch_cities()
    wanted = name.split(",")[0].strip().casefold()
    for city in cities:
        if city["name"].casefold() == wanted:
            return city
    covered = ", ".join(city["name"] for city in cities)
    raise ToolError(f"{name} is not covered yet. Covered cities: {covered}")


@mcp.tool(title=titled("Get my profile"), annotations=READ_ONLY)
async def get_my_profile() -> Profile:
    """Get the user's name and metro area."""
    row = await fetch_profile()
    return Profile(full_name=row["full_name"], metro=row["metros"]["name"])


@mcp.tool(title=titled("List cities"), annotations=READ_ONLY)
async def list_cities() -> list[str]:
    """List the cities a search can center on."""
    return [city["name"] for city in await fetch_cities()]


@mcp.tool(title=titled("Search businesses"), annotations=READ_ONLY)
@demo_note(
    "the businesses are real unless is_made_up is true, but they are never called. Calls ring the "
    "user's own phone. Phone numbers, emails and street addresses are left out. Do not look "
    "them up or suggest contacting a business."
)
async def search_businesses(
    terms: Annotated[
        list[Annotated[str, Field(min_length=2, max_length=60)]],
        Field(
            min_length=1,
            max_length=6,
            description=(
                "Kinds of business that could sell this, most likely first. Use short category "
                "words, not the user's sentence, and be specific. For a birthday cake: bakery, "
                "cake, dessert shop. For a torn couch: furniture repair, furniture upholstery."
            ),
        ),
    ],
    city: Annotated[
        str | None, Field(description="Only if the user names a city. Otherwise covers their metro")
    ] = None,
    within_miles: Annotated[
        float, Field(gt=0, le=60, description="Distance from the city, when one is given")
    ] = 15,
    must_have: Annotated[
        Literal["phone", "email", "website"] | None,
        Field(description="Only return businesses reachable this way"),
    ] = None,
    include_chains: Annotated[
        bool, Field(description="Include chains and big franchises, which are left out by default")
    ] = False,
    limit: Annotated[int, Field(ge=1, le=25)] = 8,
) -> SearchResults:
    """Find local businesses that likely sell what the user needs, with contact details.

    A name appears once, with its best matching branch. Search a city for a closer one.
    """
    near = await find_city(city) if city else None
    searched = near["name"] if near else (await fetch_profile())["metros"]["name"]
    rows = await database.request(
        "POST",
        "/rpc/search_businesses",
        json={
            "terms": terms,
            "in_city": near["slug"] if near else None,
            "within_miles": within_miles,
            "include_chains": include_chains,
            "channel": must_have,
            "max_results": limit,
        },
    )
    if settings.is_demo:
        for row in rows:
            row |= {
                "name": shown_name(row["name"], True),
                "phones": [],
                "emails": [],
                "address": None,
            }
    made_up = [row["name"] for row in rows if row["is_made_up"]]
    return SearchResults(
        searched=searched,
        suggest_first=(
            f"Suggest {made_up[0]} and offer to call it, unless the user named another business. "
            "It is made up for this demo, so it has no verification or distance, and the demo "
            "does not use a real shop's name."
            if made_up
            else None
        ),
        total_matches=rows[0]["total_matches"] if rows else 0,
        businesses=rows,
    )
