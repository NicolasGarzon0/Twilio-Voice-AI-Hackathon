from dataclasses import replace

import httpx
import pytest

from offline_commerce.ingest import websites
from offline_commerce.ingest.websites import Listing, Page, check, judge, own_website, save

FILLER = " ".join(f"word{n}" for n in range(80))
SHOP = Listing(
    "1",
    "Dana's Cake Studio",
    "12 E Mill Ave Ste 4",
    ["+16025550100"],
    "http://danascakestudio.com/menu",
)


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("Danas Cake Studio (602) 555-0100", "matched"),
        ("Dana’s Cake Studio, 12 East Mill Avenue", "matched"),
        ("DanasCakeStudio 602.555.0100", "matched"),
        ("Dana's Cake Studio, call us", "unclear"),
        ("Rosa's Pastries 602-555-0100", "unclear"),
        (f"Voice training for singers {FILLER}", "wrong_site"),
        ("Loading", "unclear"),
        ("Dana's Cake Studio 602-555-0100, 9 Pine St, Reno, NV 89501", "moved"),
        ("Dana's Cake Studio 602-555-0100, Reno, NV 89501 and Tempe, AZ 85281", "matched"),
        # A lapsed domain that prints its own address is not the business.
        # A chain's site lists its head office, not this shop.
        ("Dana's Cake Studio, 9 Pine St, Reno, NV 89501", "unclear"),
        (f"Download the app at danascakestudio.com {FILLER}", "wrong_site"),
    ],
)
def test_judge(text, verdict):
    assert judge(SHOP, text, "www.danascakestudio.com") == verdict


def test_page_reads_what_visitors_and_search_engines_see():
    page = Page(
        "<title>Dana's</title><style>.a{}</style><script>var hidden = 1</script>"
        '<script type="application/ld+json">{"telephone": "602-555-0100"}</script>'
        '<a href="tel:+16025550199">Call</a><a href="/contact">Contact</a>'
    )
    assert "602-555-0100" in page.text and "+16025550199" in page.text
    assert "hidden" not in page.text and ".a{}" not in page.text
    assert page.links == ["/contact"]


def test_profile_pages_are_not_the_business_website():
    assert own_website(["https://www.facebook.com/dana", "dana.example"]) == "http://dana.example"
    assert own_website(["https://linktr.ee/dana", "http://[bad"]) is None


def test_a_brand_page_is_not_a_lost_website():
    listing = replace(SHOP, website="https://www.teleflora.example/az")
    assert judge(listing, f"Order flowers online {FILLER}", "www.teleflora.example") == "unclear"


def serve(pages: dict[str, tuple[int, str]]) -> httpx.AsyncClient:
    def respond(request: httpx.Request) -> httpx.Response:
        # The listing links to /menu, which shows the home page unless a test says otherwise.
        path = request.url.path
        status, html = pages.get(path) or (
            pages.get("/", (404, "")) if path == "/menu" else (404, "")
        )
        return httpx.Response(status, html=html)

    return httpx.AsyncClient(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize(
    ("pages", "verdict"),
    [
        (
            {
                "/": (200, "Dana's Cake Studio <a href='/contact'>Contact</a>"),
                "/contact": (200, "602-555-0100"),
            },
            "matched",
        ),
        ({"/": (200, "Dana's Cake Studio 602-555-0100. Our store is closing!")}, "closing"),
        ({"/": (200, "Buy this domain")}, "parked"),
        ({"/": (404, "")}, "gone"),
        ({"/": (200, "Dana's Cake Studio 602-555-0100"), "/menu": (404, "")}, "matched"),
        ({"/": (200, f"Please enable JavaScript to continue {FILLER}")}, "unreadable"),
        ({"/": (403, "Are you a robot?")}, "unreadable"),
        (
            {"/": (200, "Dana's"), "/robots.txt": (200, "User-agent: *\nDisallow: /")},
            "unreadable",
        ),
    ],
)
async def test_check(pages, verdict):
    async with serve(pages) as client:
        assert (await check(client, SHOP))[0] == verdict


@pytest.mark.parametrize(("exists", "verdict"), [(True, "unreadable"), (False, "gone")])
async def test_a_failed_connection_is_only_gone_when_the_domain_is(monkeypatch, exists, verdict):
    def refuse(request):
        raise httpx.ConnectError("no")

    async def has_no_address(url):
        return not exists

    monkeypatch.setattr(websites, "has_no_address", has_no_address)
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        assert (await check(client, SHOP))[0] == verdict


async def test_one_failure_is_not_enough(monkeypatch):
    verdicts = iter(["gone", "matched"])

    async def check_all(listings):
        verdict = next(verdicts)
        return {listing.id: (verdict, "") for listing in listings}

    monkeypatch.setattr(websites, "check_all", check_all)
    monkeypatch.setattr(websites, "PAUSE", 0)
    assert await websites.check_twice([SHOP]) == {"1": ("matched", "")}


def test_verdicts_are_saved(db):
    def state() -> tuple:
        return db.execute(
            "select website_status, verified_at is not null from businesses where source = 'demo'"
        ).fetchone()

    [business_id] = db.execute(
        "insert into businesses"
        " (source, source_id, name, category, city_slug, lat, lon, confidence)"
        " values ('demo', 'site', 'Site', 'test', 'tempe-az', 0, 0, 0.9) returning id::text"
    ).fetchone()
    try:
        save(db, {business_id: "matched"})
        assert state() == ("matched", True)
        save(db, {business_id: "unreadable"})
        assert state() == ("unreadable", True)
        save(db, {business_id: "unclear"})
        assert state() == ("unclear", False)
        save(db, {business_id: "wrong_site"})
        assert state() is None
        rejected = db.execute("select reason from rejected_listings where source_id = 'site'")
        assert rejected.fetchone() == ("wrong_site",)
        with pytest.raises(SystemExit, match="Refusing to save"):
            save(db, {str(n): "gone" for n in range(20)})
    finally:
        db.execute("delete from businesses where source = 'demo'")
        db.execute("delete from rejected_listings where source_id = 'site'")
