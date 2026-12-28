"""The tools Claude sees."""

from typing import Annotated, Literal
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.supabase import SupabaseProvider
from pydantic import BaseModel, Field

from offline_commerce import database
from offline_commerce.config import settings

INSTRUCTIONS = """\
Finds local businesses near the user, including ones that only take orders by
phone or email. The user picked a home city when they signed up, so search
without asking where they live. Pass a city only when they name another one.

Listings give a category and contact details, not products, prices or stock.
Present results as likely matches and never state a price or availability.
This server cannot contact a business yet. Offer the user the phone number,
email or website instead.
"""

mcp = FastMCP(
    "Offline Commerce",
    instructions=INSTRUCTIONS,
    auth=SupabaseProvider(project_url=settings.supabase_url, base_url=settings.public_url),
)

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}


class Profile(BaseModel):
    full_name: str
    home_city: str
    metro: str
    preferred_language: Literal["en", "es"]


class Business(BaseModel):
    id: UUID
    name: str
    category: str
    address: str | None
    city: str
    distance_miles: float = Field(description="From the center of the search city")
    phones: list[str]
    emails: list[str]
    websites: list[str]
    is_chain: bool
    confidence: float = Field(description="0 to 1: how sure the source is that this place exists")


class SearchResults(BaseModel):
    searched_near: str
    total_matches: int
    businesses: list[Business]


async def fetch_cities() -> list[dict]:
    return await database.request(
        "GET", "/cities", params={"select": "slug,name,metros(name)", "order": "name"}
    )


async def fetch_profile() -> dict:
    rows = await database.request(
        "GET",
        "/profiles",
        params={
            "id": f"eq.{database.user_id()}",
            "select": "full_name,preferred_language,cities(slug,name,metros(name))",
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


@mcp.tool(annotations=READ_ONLY)
async def get_my_profile() -> Profile:
    """Get the user's name, home city and preferred language."""
    row = await fetch_profile()
    return Profile(
        full_name=row["full_name"],
        home_city=row["cities"]["name"],
        metro=row["cities"]["metros"]["name"],
        preferred_language=row["preferred_language"],
    )


@mcp.tool(annotations=READ_ONLY)
async def list_cities() -> list[str]:
    """List the cities this directory covers."""
    return [city["name"] for city in await fetch_cities()]


@mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": True, "openWorldHint": False})
async def set_home_city(city: Annotated[str, Field(description="City name, such as Tempe")]) -> str:
    """Change the user's home city. Only call this when they ask to change it."""
    match = await find_city(city)
    rows = await database.request(
        "PATCH",
        "/profiles",
        params={"id": f"eq.{database.user_id()}"},
        json={"city_slug": match["slug"]},
    )
    if not rows:
        raise ToolError(f"No profile yet. Finish signing up at {settings.public_url}/account")
    return f"Home city is now {match['name']}."


@mcp.tool(annotations=READ_ONLY)
async def search_businesses(
    terms: Annotated[
        list[Annotated[str, Field(min_length=2, max_length=60)]],
        Field(
            min_length=1,
            max_length=6,
            description=(
                "Kinds of business that could sell this, most likely first. Use short category "
                "words, not the user's sentence. For a birthday cake: bakery, cake, dessert shop."
            ),
        ),
    ],
    city: Annotated[
        str | None, Field(description="Only if the user names a city other than home")
    ] = None,
    within_miles: Annotated[float, Field(gt=0, le=60)] = 15,
    must_have: Annotated[
        Literal["phone", "email", "website"] | None,
        Field(description="Only return businesses reachable this way"),
    ] = None,
    include_chains: Annotated[
        bool, Field(description="Include national chains, which are left out by default")
    ] = False,
    limit: Annotated[int, Field(ge=1, le=25)] = 8,
) -> SearchResults:
    """Find local businesses that likely sell what the user needs, with contact details."""
    near = await find_city(city) if city else (await fetch_profile())["cities"]
    rows = await database.request(
        "POST",
        "/rpc/search_businesses",
        json={
            "terms": terms,
            "in_city": near["slug"],
            "within_miles": within_miles,
            "include_chains": include_chains,
            "channel": must_have,
            "max_results": limit,
        },
    )
    return SearchResults(
        searched_near=near["name"],
        total_matches=rows[0]["total_matches"] if rows else 0,
        businesses=rows,
    )
