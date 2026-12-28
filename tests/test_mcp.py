import httpx
import pytest
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.exceptions import ToolError

CATEGORY = "xylophone tuner"  # Nothing real matches, so loaded listings cannot interfere.


@pytest.fixture
def vendors(db):
    db.execute("delete from businesses where source = 'demo'")
    db.cursor().executemany(
        """
        insert into businesses
          (source, source_id, name, category, category_terms, city_slug, lat, lon,
           phones, emails, is_chain, is_active, confidence)
        select 'demo', %s, %s, 'xylophone_tuner', %s, slug, lat, lon, %s, %s, %s, %s, 0.9
        from cities where slug = %s
        """,
        [
            ("near", "Tempe Tuning", CATEGORY, ["+16025550101"], [], False, True, "tempe-az"),
            ("far", "Mesa Tuning", CATEGORY, [], ["hi@example.com"], False, True, "mesa-az"),
            ("chain", "TuneCo", CATEGORY, ["+16025550103"], [], True, True, "tempe-az"),
            ("gone", "Closed Tuning", CATEGORY, ["+16025550104"], [], False, False, "tempe-az"),
        ],
    )
    yield
    db.execute("delete from businesses where source = 'demo'")


def claude(server: str, token: str) -> Client:
    return Client(f"{server}/mcp", auth=BearerAuth(token))


async def names(client: Client, **arguments) -> list[str]:
    result = await client.call_tool("search_businesses", {"terms": [CATEGORY], **arguments})
    return [business["name"] for business in result.structured_content["businesses"]]


def test_signed_out_requests_point_to_the_login(server):
    response = httpx.post(f"{server}/mcp", json={})
    assert response.status_code == 401
    metadata_url = response.headers["www-authenticate"].split('resource_metadata="')[1].rstrip('"')
    metadata = httpx.get(metadata_url).json()
    assert metadata["resource"] == f"{server}/mcp"
    assert metadata["authorization_servers"][0].endswith("/auth/v1")


async def test_search_starts_from_the_home_city(server, connect, vendors):
    async with claude(server, connect("tempe-az")) as client:
        assert await names(client) == ["Tempe Tuning", "Mesa Tuning"]
    async with claude(server, connect("mesa-az")) as client:
        assert await names(client) == ["Mesa Tuning", "Tempe Tuning"]


async def test_search_filters(server, connect, vendors):
    async with claude(server, connect("tempe-az")) as client:
        assert await names(client, city="Mesa, AZ") == ["Mesa Tuning", "Tempe Tuning"]
        assert await names(client, within_miles=2) == ["Tempe Tuning"]
        assert await names(client, must_have="email") == ["Mesa Tuning"]
        assert "TuneCo" in await names(client, include_chains=True)
        with pytest.raises(ToolError, match="Tucson is not covered yet"):
            await names(client, city="Tucson")


async def test_changing_home_city_affects_only_that_user(server, connect):
    dana, sam = connect("tempe-az"), connect("tempe-az")
    async with claude(server, dana) as client:
        await client.call_tool("set_home_city", {"city": "Gilbert"})
        profile = await client.call_tool("get_my_profile")
        assert profile.structured_content["home_city"] == "Gilbert"
    async with claude(server, sam) as client:
        profile = await client.call_tool("get_my_profile")
        assert profile.structured_content["home_city"] == "Tempe"


async def test_unfinished_signup_is_explained(server, connect):
    async with claude(server, connect(city_slug=None)) as client:
        with pytest.raises(ToolError, match="Finish signing up"):
            await client.call_tool("get_my_profile")


def test_people_cannot_read_each_others_profiles(server, connect, db):
    connect("tempe-az")
    token = connect("mesa-az")
    from offline_commerce.config import settings

    response = httpx.get(
        f"{settings.supabase_url}/rest/v1/profiles",
        headers={"apikey": settings.supabase_publishable_key, "Authorization": f"Bearer {token}"},
    )
    assert [row["city_slug"] for row in response.json()] == ["mesa-az"]
