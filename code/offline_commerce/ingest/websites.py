"""Check that each listing's website still belongs to an open business.

    uv run --group ingest python -m offline_commerce.ingest.websites --metro phoenix

A listing is verified when its own website shows its name together with its phone
number or street address. One whose website is gone, for sale, about something
else, in another state or announcing a closure is deleted, and remembered so that the
next load does not bring it back.
"""

import argparse
import asyncio
import json
import os
import re
import socket
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import psycopg

from offline_commerce.ingest.matching import SAME_NAME, name_words

# Fully checked first. Widen this once the results look right.
CATEGORIES = [
    "bakery", "cupcake_shop", "dessert_shop", "florist", "flowers_and_gifts_store",
]  # fmt: skip
USER_AGENT = "Mozilla/5.0 (compatible; ListingCheck/1.0)"
TIMEOUT = 15
PAGE_BYTES = 1_500_000
AT_ONCE = 30
PAUSE = 120
EXTRA_PAGES = 3
# Below this many words a page is probably drawn by JavaScript, so its silence means nothing.
MIN_WORDS = 60

MATCHED = "matched"
UNCLEAR = "unclear"
UNREADABLE = "unreadable"
FAILED = ("closing", "gone", "moved", "parked", "wrong_site")

# Profile pages and link lists, which are not the business's own website.
SHARED_HOSTS = re.compile(
    r"(^|\.)(facebook|instagram|linktr|yelp|tiktok|x|twitter|youtube|linkedin|google|etsy"
    r"|doordash|ubereats|grubhub)\.(com|ee)$"
)
PHONE = re.compile(
    r"(?<!\d)(?:\+?1[\s.-]*)?\(?([2-9]\d{2})\)?[\s.\-–/]*(\d{3})[\s.\-–]*(\d{4})(?!\d)"
)
CLOSING = re.compile(
    r"\b(store (is )?closing(?! (at|early|hours|time))|permanently closed"
    r"|clos(ed|ing) (our|its) doors|going out of business|no longer in business"
    r"|we (have|are) (now )?(permanently clos(ed|ing)|clos(ed|ing) (permanently|for good)))\b",
    re.I,
)
PARKED = re.compile(
    r"(domain (name )?(is |may be )?for sale|buy this domain|parked free|domain has expired"
    r"|this domain (is|has been) (parked|registered)|website is no longer available"
    r"|account (has been )?suspended)",
    re.I,
)
# Pages that greet a script instead of showing the shop.
BLOCKED = re.compile(
    r"(enable javascript|javascript (is )?(required|disabled)|verify(ing)? (that )?you are"
    r"|are you (a )?(human|robot)|captcha|access denied|you have been blocked|just a moment"
    r"|security check|checking your browser|unsupported browser|browser is not supported)",
    re.I,
)
STATE_AND_ZIP = re.compile(r"\b([A-Z]{2}|Arizona)[,.\s]+(\d{5})(?!\d)")
STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ"
    " NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY Arizona".split()
)
USEFUL_PAGE = re.compile(r"contact|about|location|visit|find-us|hours", re.I)


@dataclass(frozen=True)
class Listing:
    id: str
    name: str
    address: str | None
    phones: list[str]
    website: str


class Page(HTMLParser):
    """The words a visitor or a search engine sees, plus the links."""

    def __init__(self, html: str):
        super().__init__()
        self.parts: list[str] = []
        self.links: list[str] = []
        self.hidden = 0
        self.feed(html)
        self.close()
        self.text = " ".join(" ".join(self.parts).split())

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "style" or (
            # Structured data often holds the only copy of the phone and address.
            tag == "script" and attributes.get("type") != "application/ld+json"
        ):
            self.hidden += 1
        elif tag == "meta" and attributes.get("content"):
            kind = attributes.get("name") or attributes.get("property") or ""
            if kind.lower() in ("description", "og:title", "og:site_name", "og:description"):
                self.parts.append(attributes["content"])
        elif tag == "a" and attributes.get("href"):
            href = attributes["href"].strip()
            if href.lower().startswith("tel:"):
                self.parts.append(href[4:])
            else:
                self.links.append(href)
        elif tag == "img" and attributes.get("alt"):
            self.parts.append(attributes["alt"])

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def own_website(websites: list[str]) -> str | None:
    """The first link that is the business's own site."""
    for website in websites:
        url = website if "//" in website else f"http://{website}"
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            continue
        if "." in host and not SHARED_HOSTS.search(host):
            return url
    return None


def shows_address(text: str, address: str | None) -> bool:
    """Whether the street number and street name appear together."""
    parts = re.match(
        r"(\d+)\s+(?:[NSEW]\.?\s+|(?:north|south|east|west)\s+)?(\w+)", address or "", re.I
    )
    if not parts:
        return False
    number, street = parts.groups()
    direction = r"(?:[NSEW]\.?|north|south|east|west)"
    return bool(re.search(rf"\b{number}\s+(?:{direction}\s+)?{re.escape(street)}\b", text, re.I))


def once_theirs(name: str, website: str) -> bool:
    """Whether the address was clearly picked for this business, not a shared or brand page."""
    host = re.sub(r"\W", "", (urlsplit(website).hostname or "").removeprefix("www."))
    return sum(len(word) for word in name_words(name) if word in host) >= len(host) / 2


def judge(listing: Listing, text: str, host: str) -> str:
    """Compare a website's text with the listing it is supposed to belong to."""
    # A lapsed domain still prints its own address, which looks like the business name.
    bare_host = host.removeprefix("www.")
    text = re.sub(rf"(www\.)?{re.escape(bare_host)}", " ", text, flags=re.I)

    words = set(re.findall(r"\w+", re.sub(r"['’]", "", text.lower())))
    wanted = name_words(listing.name)
    run_together = re.sub(r"\W", "", listing.name.lower())
    named = len(wanted & words) / len(wanted) if wanted else 0
    if len(run_together) > 5 and run_together in words:
        named = 1
    shown = {"+1" + "".join(found) for found in PHONE.findall(text)}
    has_phone = bool(shown & set(listing.phones))
    has_address = shows_address(text, listing.address)

    states = {s for s, _ in STATE_AND_ZIP.findall(text) if s in STATES}
    # Without the shop's own phone, an address elsewhere may just be a chain's head office.
    if has_phone and states and not states & {"AZ", "Arizona"} and not has_address:
        return "moved"
    if named >= SAME_NAME and (has_phone or has_address):
        return MATCHED
    if (
        not wanted & words
        and not has_phone
        and not has_address
        and len(words) >= MIN_WORDS
        and once_theirs(listing.name, listing.website)
    ):
        return "wrong_site"
    return UNCLEAR


async def read(client: httpx.AsyncClient, url: str) -> tuple[int, str, str]:
    """Return the status, final address and HTML of a page."""
    async with client.stream("GET", url) as response:
        body = b""
        if "html" in response.headers.get("content-type", "html"):
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) >= PAGE_BYTES:
                    break
        html = body.decode(response.encoding or "utf-8", errors="replace")
        return response.status_code, str(response.url), html


async def allowed(client: httpx.AsyncClient, url: str) -> bool:
    status, _, rules = await read(client, urljoin(url, "/robots.txt"))
    if status != 200:
        return True
    robots = RobotFileParser()
    robots.parse(rules.splitlines())
    return robots.can_fetch(USER_AGENT, url)


async def check(client: httpx.AsyncClient, listing: Listing) -> tuple[str, str]:
    """Return the verdict and the start of what the site said."""
    try:
        if not await allowed(client, listing.website):
            return UNREADABLE, ""
        status, url, html = await read(client, listing.website)
        if status in (404, 410):
            # A dead inner page says nothing about the site it was on.
            status, url, html = await read(client, urljoin(listing.website, "/"))
            if status in (404, 410):
                return "gone", f"{status} {Page(html).text[:100]}"
        if status >= 400:
            return UNREADABLE, ""
        page = Page(html)
        host = urlsplit(url).hostname or ""
        text = page.text
        said = text[:120]
        if BLOCKED.search(text[:2000]):
            return UNREADABLE, said
        # Only the home page counts here. Elsewhere these words tend to be old news.
        if CLOSING.search(text):
            return "closing", said
        if PARKED.search(text):
            return "parked", said
        verdict = judge(listing, text, host)
        if verdict not in (UNCLEAR, "wrong_site"):
            return verdict, said
        # The phone and address are often only on a contact page.
        links = dict.fromkeys(urljoin(url, link).split("#")[0] for link in page.links)
        useful = [
            link
            for link in links
            if link != url and urlsplit(link).hostname == host and USEFUL_PAGE.search(link)
        ]
        for link in useful[:EXTRA_PAGES]:
            try:
                status, _, html = await read(client, link)
            except httpx.HTTPError:
                continue
            if status == 200:
                text += " " + Page(html).text
        return judge(listing, text, host), said
    except httpx.ConnectError:
        if await has_no_address(listing.website):
            return "gone", "No such domain"
        return UNREADABLE, ""
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return UNREADABLE, ""


async def has_no_address(url: str) -> bool:
    """Whether the domain itself no longer exists, as opposed to a passing failure."""
    bare_host = (urlsplit(url).hostname or "").removeprefix("www.")
    for host in (bare_host, f"www.{bare_host}"):
        try:
            await asyncio.get_running_loop().getaddrinfo(host, 443)
        except socket.gaierror as error:
            if error.errno not in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)):
                return False
        else:
            return False
    return True


async def check_all(listings: list[Listing]) -> dict[str, tuple[str, str]]:
    slots = asyncio.Semaphore(AT_ONCE)
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=AT_ONCE),
    ) as client:

        async def run(listing: Listing) -> tuple[str, tuple[str, str]]:
            async with slots:
                try:
                    # A slow drip can outlast the per-read timeout.
                    async with asyncio.timeout(TIMEOUT * 4):
                        return listing.id, await check(client, listing)
                except TimeoutError:
                    return listing.id, (UNREADABLE, "")

        return dict(await asyncio.gather(*map(run, listings)))


def with_websites(conn: psycopg.Connection, metro: str, categories: list[str]) -> list[Listing]:
    """Active listings in these categories that have a website of their own."""
    rows = conn.execute(
        "select b.id::text, b.name, b.address, b.phones, b.websites"
        " from public.businesses b join public.cities c on c.slug = b.city_slug"
        " where b.source = 'overture' and b.is_active and c.metro_slug = %s"
        " and b.category = any(%s) and b.websites <> '{}'",
        (metro, categories),
    ).fetchall()
    return [
        Listing(id, name, address, phones, website)
        for id, name, address, phones, websites in rows
        if (website := own_website(websites))
    ]


def save(conn: psycopg.Connection, results: dict[str, str]) -> None:
    """Record each verdict. An unread site keeps its last good check until that expires."""
    readable = [v for v in results.values() if v != UNREADABLE]
    failed = [v for v in readable if v in FAILED]
    if len(readable) >= 20 and len(failed) > len(readable) / 2:
        raise SystemExit(
            f"Refusing to save: {len(failed)} of {len(readable)} websites failed."
            " The check looks wrong, not the listings."
        )
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "update public.businesses set website_status = %(verdict)s,"
            " website_checked_at = now(),"
            " verified_at = case when %(verdict)s = 'matched' then now()"
            "  when %(verdict)s = 'unreadable' then verified_at end"
            " where id = %(id)s",
            [{"id": id, "verdict": v} for id, v in results.items() if v not in FAILED],
        )
        cur.executemany(
            "with deleted as ("
            "  delete from public.businesses where id = %(id)s returning source_id, websites)"
            " insert into public.rejected_listings (source_id, websites, reason)"
            " select source_id, websites, %(verdict)s from deleted"
            " on conflict (source_id) do update set websites = excluded.websites,"
            "  reason = excluded.reason, rejected_at = now()",
            [{"id": id, "verdict": v} for id, v in results.items() if v in FAILED],
        )


async def check_twice(listings: list[Listing]) -> dict[str, tuple[str, str]]:
    """Fail a website only when it fails again after a pause."""
    checked = await check_all(listings)
    failed = [listing for listing in listings if checked[listing.id][0] in FAILED]
    if failed:
        await asyncio.sleep(PAUSE)
        checked |= await check_all(failed)
    return checked


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--metro", default="phoenix")
    parser.add_argument("--categories", nargs="+", default=CATEGORIES)
    parser.add_argument(
        "--dry-run", action="store_true", help="Print each verdict and save nothing"
    )
    args = parser.parse_args()

    with psycopg.connect(os.environ["SUPABASE_DB_URL"], autocommit=True) as conn:
        listings = with_websites(conn, args.metro, args.categories)
    checked = asyncio.run(check_twice(listings))
    results = {id: verdict for id, (verdict, _) in checked.items()}
    for listing in listings:
        if args.dry_run or results[listing.id] in FAILED:
            verdict, said = checked[listing.id]
            print(verdict, listing.name, listing.website, said, sep="\t")
    if not args.dry_run:
        # Reconnect: the pooler may drop a connection left idle during the checks.
        with psycopg.connect(os.environ["SUPABASE_DB_URL"], autocommit=True) as conn:
            save(conn, results)
    print(json.dumps(Counter(results.values()), indent=2))


if __name__ == "__main__":
    main()
