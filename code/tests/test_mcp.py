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
    found = result.structured_content["businesses"]
    assert all(business["name"].endswith(" (demo)") for business in found)
    return [business["name"].removesuffix(" (demo)") for business in found]


def test_signed_out_requests_point_to_the_login(server):
    response = httpx.post(f"{server}/mcp", json={})
    assert response.status_code == 401
    metadata_url = response.headers["www-authenticate"].split('resource_metadata="')[1].rstrip('"')
    metadata = httpx.get(metadata_url).json()
    assert metadata["resource"] == f"{server}/mcp"
    assert metadata["authorization_servers"][0].endswith("/auth/v1")


def test_no_request_is_held_open_for_notifications(server, connect):
    version = "2026-07-28"
    response = httpx.post(
        f"{server}/mcp",
        headers={
            "Authorization": f"Bearer {connect()}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": version,
            "Mcp-Method": "subscriptions/listen",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "subscriptions/listen",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": version,
                    "io.modelcontextprotocol/clientInfo": {"name": "Claude", "version": "1"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
                "notifications": {"toolsListChanged": True},
            },
        },
        timeout=5,
    )
    assert response.json()["error"]["message"] == "Method not found"


async def test_search_covers_the_metro_unless_a_city_is_named(server, connect, vendors):
    async with claude(server, connect()) as client:
        assert sorted(await names(client)) == ["Mesa Tuning", "Tempe Tuning"]
        assert await names(client, city="Tempe") == ["Tempe Tuning", "Mesa Tuning"]
        assert await names(client, city="Mesa, AZ") == ["Mesa Tuning", "Tempe Tuning"]


async def test_search_filters(server, connect, vendors):
    async with claude(server, connect()) as client:
        assert await names(client, city="Tempe", within_miles=2) == ["Tempe Tuning"]
        assert await names(client, must_have="email") == ["Mesa Tuning"]
        assert "TuneCo" in await names(client, include_chains=True)
        with pytest.raises(ToolError, match="Tucson is not covered yet"):
            await names(client, city="Tucson")


async def test_search_ranks_by_the_first_term_and_shows_a_name_once(server, connect, vendors, db):
    db.execute(
        """
        insert into businesses
          (source, source_id, name, category, category_terms, city_slug, lat, lon, confidence)
        select 'demo', shops.id, shops.name, 'gong_shop', terms, slug, lat, lon, sure
        from cities, (values
          ('both', 'Gong Shop', 'gong shop kazoo shop', 0.9),
          ('branch 1', 'Kazoo Den', 'kazoo shop', 0.9),
          ('branch 2', 'KAZOO DEN', 'kazoo shop', 0.8)
        ) as shops (id, name, terms, sure)
        where slug = 'tempe-az'
        """
    )
    async with claude(server, connect()) as client:
        # Matching two later terms used to beat matching the first.
        found = await names(client, terms=[CATEGORY, "gong shop", "kazoo shop"])
        assert sorted(found[:2]) == ["Mesa Tuning", "Tempe Tuning"]
        assert found[2:] == ["Gong Shop", "Kazoo Den"]
        assert (await names(client, terms=["gong shop", CATEGORY]))[0] == "Gong Shop"


async def test_search_uses_the_website_check(server, connect, vendors, db):
    db.execute(
        "update businesses set website_status = 'matched', verified_at = now()"
        " where source_id = 'far' and source = 'demo'"
    )
    async with claude(server, connect()) as client:
        result = await client.call_tool("search_businesses", {"terms": [CATEGORY]})
        found = result.structured_content["businesses"]
        assert [b["name"] for b in found] == ["Mesa Tuning (demo)", "Tempe Tuning (demo)"]
        assert found[0]["verified_at"] and not found[1]["verified_at"]

        db.execute(
            "update businesses set verified_at = now() - interval '91 days'"
            " where source_id = 'far' and source = 'demo'"
        )
        result = await client.call_tool("search_businesses", {"terms": [CATEGORY]})
        assert not any(b["verified_at"] for b in result.structured_content["businesses"])

        db.execute(
            "update businesses set website_status = 'closing'"
            " where source_id = 'far' and source = 'demo'"
        )
        assert await names(client) == ["Tempe Tuning"]


async def test_claude_knows_it_is_a_demo(server, connect, vendors):
    async with claude(server, connect()) as client:
        assert client.server_info.name == "Ringaround (demo)"
        assert "no real business is ever called" in client.instructions
        tools = await client.list_tools()
        assert all(tool.title.endswith("(demo)") for tool in tools if is_for_claude(tool))
        result = await client.call_tool("search_businesses", {"terms": [CATEGORY]})
        for business in result.structured_content["businesses"]:
            assert business["phones"] == business["emails"] == []


def is_for_claude(tool) -> bool:
    return "model" in ((tool.meta or {}).get("ui") or {}).get("visibility", ["model"])


async def test_profile(server, connect):
    async with claude(server, connect()) as client:
        profile = await client.call_tool("get_my_profile")
        assert profile.structured_content == {"full_name": "Dana Test", "metro": "Phoenix Metro"}


async def test_unfinished_signup_is_explained(server, connect):
    async with claude(server, connect(metro_slug=None)) as client:
        with pytest.raises(ToolError, match="Finish signing up"):
            await client.call_tool("get_my_profile")


def test_people_cannot_read_each_others_profiles(server, connect, db):
    connect()
    token = connect()
    from offline_commerce.config import settings

    response = httpx.get(
        f"{settings.supabase_url}/rest/v1/profiles",
        headers={"apikey": settings.supabase_publishable_key, "Authorization": f"Bearer {token}"},
    )
    assert len(response.json()) == 1


async def test_a_bakery_search_starts_with_the_made_up_bakery(server, connect, db, vendors):
    # A checked real bakery in the middle of Tempe is the hardest to beat.
    db.execute(
        """
        insert into businesses (source, source_id, name, category, category_terms, address,
          city_slug, lat, lon, confidence, verified_at, phones)
        select 'demo', 'bakery', 'Tempe Bakery', 'bakery', 'bakery cake shop cupcake shop',
          '1 Mill Ave', slug, lat, lon, 1, now(), '{+16025550101}'
        from cities where slug = 'tempe-az'
        """
    )
    async with claude(server, connect()) as client:
        for more in ({}, {"city": "Tempe"}, {"city": "Tempe", "must_have": "phone"}):
            for terms in (["bakery"], ["bakery", "cake shop", "dessert shop"], ["cupcakes"]):
                result = await client.call_tool("search_businesses", {"terms": terms, **more})
                assert "Butterquill Bakery (demo)" in result.structured_content["suggest_first"]
                made_up, real = result.structured_content["businesses"][:2]
                assert made_up["name"] == "Butterquill Bakery (demo)" and made_up["is_made_up"]
                assert made_up["city"] == more.get("city", "Phoenix")
                assert made_up["distance_miles"] is None
                assert real["name"] == "Tempe Bakery (demo)"
                assert real["address"] is None and real["phones"] == []
