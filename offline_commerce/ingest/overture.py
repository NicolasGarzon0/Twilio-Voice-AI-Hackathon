"""Load a metro's businesses from Overture Maps into the database.

    uv run --group ingest python -m offline_commerce.ingest.overture --metro phoenix

Overture is an open dataset of places published monthly on public S3, so this
needs no API key. Re-running is safe: rows are updated in place, and listings
that no longer pass the filters or left the source are deleted.
"""

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import astuple, dataclass, fields, replace
from datetime import date, timedelta

import psycopg
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs

from offline_commerce.ingest.matching import same_name

BUCKET = "overturemaps-us-west-2"
COLUMNS = [
    "id", "names", "taxonomy", "basic_category", "addresses", "phones", "emails",
    "websites", "socials", "brand", "confidence", "operating_status", "bbox",
    "sources",
]  # fmt: skip
MIN_CONFIDENCE = 0.75
# These two date each record. Other sources stamp the day the file was delivered,
# so an old date from them would never show up.
DATED_SOURCES = {"Microsoft", "Foursquare"}
MAX_AGE = timedelta(days=2 * 365)
RETRY_REJECTED_DAYS = 180
CLOSED = ("permanently_closed", "temporarily_closed")
# Places nobody buys from: parks, churches, courthouses, mountains.
EXCLUDED_ROOTS = {"community_and_government", "cultural_and_historic", "geographic_entities"}
US_PHONE = re.compile(r"\+1[2-9]\d{9}")
# Listings this close, about 300 meters, can be the same shop.
NEARBY_DEGREES = 0.003
# A number on more listings than this is a call center, not a shop.
MAX_LISTINGS_PER_PHONE = 30
# A name with this many listings in one metro is a chain, whatever the source says.
CHAIN_LISTINGS = 6


@dataclass(frozen=True)
class Business:
    source_id: str
    name: str
    category: str
    category_terms: str
    category_parents: str
    address: str | None
    postcode: str | None
    city_slug: str
    lat: float
    lon: float
    phones: list[str]
    emails: list[str]
    websites: list[str]
    socials: list[str]
    is_chain: bool
    confidence: float


FIELDS = [f.name for f in fields(Business)]


def words(slugs: Iterable[str | None]) -> str:
    return " ".join(s.replace("_", " ") for s in slugs if s)


def is_stale(place: dict, as_of: date) -> bool:
    """Whether the record behind this place is too old to trust."""
    records = [s for s in place["sources"] or [] if not s["dataset"].startswith("Overture")]
    if not records or records[0]["dataset"] not in DATED_SOURCES or not records[0]["update_time"]:
        return False
    return date.fromisoformat(records[0]["update_time"][:10]) < as_of - MAX_AGE


def to_business(
    place: dict, city_by_name: dict[tuple[str, str], str], as_of: date
) -> tuple[Business | None, str]:
    """Return a business, or None with the reason the place was skipped."""
    taxonomy = place["taxonomy"] or {}
    hierarchy = taxonomy.get("hierarchy") or []
    name = ((place["names"] or {}).get("primary") or "").strip()
    address = (place["addresses"] or [{}])[0]
    state = (address.get("region") or "").removeprefix("US-")
    city = city_by_name.get(((address.get("locality") or "").strip().lower(), state))
    phones = [p for p in place["phones"] or [] if US_PHONE.fullmatch(p)]
    emails, websites, socials = (
        [value.strip() for value in place[field] or [] if value and value.strip()]
        for field in ("emails", "websites", "socials")
    )

    if place["operating_status"] in CLOSED:
        return None, "closed"
    if place["operating_status"] != "open":
        return None, "not known to be open"
    if not name or not hierarchy:
        return None, "no name or category"
    if hierarchy[0] in EXCLUDED_ROOTS:
        return None, "not a business"
    if place["confidence"] is None or place["confidence"] < MIN_CONFIDENCE:
        return None, "low confidence"
    if city is None:
        return None, "outside listed cities"
    # The agent reaches businesses by call and text only.
    if not phones:
        return None, "no phone"
    if is_stale(place, as_of):
        return None, "stale record"

    brand = place["brand"] or {}
    return Business(
        source_id=place["id"],
        name=name,
        category=hierarchy[-1],
        category_terms=words([hierarchy[-1], *(taxonomy.get("alternates") or [])]),
        category_parents=words([*hierarchy[:-1], place["basic_category"]]),
        address=address.get("freeform") or None,
        postcode=address.get("postcode") or None,
        city_slug=city,
        lat=place["bbox"]["ymin"],
        lon=place["bbox"]["xmin"],
        phones=phones,
        emails=emails,
        websites=websites,
        socials=socials,
        is_chain=bool(brand.get("wikidata") or (brand.get("names") or {}).get("primary")),
        confidence=place["confidence"],
    ), "loaded"


def same_shop(a: Business, name: str, lat: float, lon: float) -> bool:
    near = abs(a.lat - lat) < NEARBY_DEGREES and abs(a.lon - lon) < NEARBY_DEGREES
    return near and same_name(a.name, name)


def trunk(name: str) -> str:
    """A name without its branch: "Crumbl" for "Crumbl - Tempe"."""
    return " ".join(re.findall(r"\w+", re.sub(r"['’]", "", name.split(" - ")[0].lower())))


def beginnings(name: str) -> list[str]:
    """Shorter names it starts with: "big brand" and "big" for "big brand tire"."""
    parts = name.split()
    return [" ".join(parts[:count]) for count in range(1, len(parts))]


def mark_chains(rows: list[Business]) -> list[Business]:
    """Mark every branch of a chain. The source gives a brand to only some of them."""
    listings = Counter(trunk(row.name) for row in rows)
    chains = {trunk(row.name) for row in rows if row.is_chain}
    chains |= {name for name, count in listings.items() if count >= CHAIN_LISTINGS}
    chains.discard("")
    # Branches also go by a longer name, or by the start of a big chain's, in the same
    # line of business.
    known = {(row.category, trunk(row.name)) for row in rows if trunk(row.name) in chains}
    starts = {
        (category, start)
        for category, name in known
        if listings[name] >= CHAIN_LISTINGS
        for start in beginnings(name)
    }

    def is_chain(row: Business) -> bool:
        name = trunk(row.name)
        return (
            name in chains
            or (row.category, name) in starts
            or any((row.category, start) in known for start in beginnings(name))
        )

    return [replace(row, is_chain=row.is_chain or is_chain(row)) for row in rows]


def select_businesses(
    places: Iterable[dict], city_by_name: dict[tuple[str, str], str], as_of: date
) -> tuple[list[Business], Counter[str]]:
    """Return the listings worth loading, and how many places met each outcome."""
    outcomes: Counter[str] = Counter()
    closed = defaultdict(list)
    candidates = []
    for place in places:
        business, outcome = to_business(place, city_by_name, as_of)
        if business:
            candidates.append(business)
            continue
        outcomes[outcome] += 1
        if outcome == "closed":
            where = place["bbox"]
            for phone in place["phones"] or []:
                name = (place["names"] or {}).get("primary") or ""
                closed[phone].append((name, where["ymin"], where["xmin"]))

    kept = []
    kept_by_phone = defaultdict(list)
    # Best listing first, so repeats of it are the ones dropped.
    for business in sorted(candidates, key=lambda b: (-b.confidence, b.source_id)):
        if any(same_shop(business, *c) for phone in business.phones for c in closed[phone]):
            outcomes["also listed as closed"] += 1
            continue
        if any(
            same_shop(business, other.name, other.lat, other.lon)
            for phone in business.phones
            if len(kept_by_phone[phone]) <= MAX_LISTINGS_PER_PHONE
            for other in kept_by_phone[phone]
        ):
            outcomes["duplicate"] += 1
            continue
        kept.append(business)
        for phone in business.phones:
            kept_by_phone[phone].append(business)
    outcomes["loaded"] = len(kept)
    return mark_chains(kept), outcomes


def open_bucket() -> fs.S3FileSystem:
    proxy = os.environ.get("HTTPS_PROXY")
    return fs.S3FileSystem(
        anonymous=True, region="us-west-2", **({"proxy_options": proxy} if proxy else {})
    )


def latest_release(bucket: fs.S3FileSystem) -> str:
    entries = bucket.get_file_info(fs.FileSelector(f"{BUCKET}/release"))
    return max(e.base_name for e in entries if e.type == fs.FileType.Directory)


def read_places(bucket: fs.S3FileSystem, release: str, bbox: tuple) -> Iterator[dict]:
    min_lon, min_lat, max_lon, max_lat = bbox
    lon, lat = pc.field("bbox", "xmin"), pc.field("bbox", "ymin")
    places = ds.dataset(
        f"{BUCKET}/release/{release}/theme=places/type=place", filesystem=bucket, format="parquet"
    )
    inside = (lon >= min_lon) & (lon <= max_lon) & (lat >= min_lat) & (lat <= max_lat)
    for batch in places.to_batches(columns=COLUMNS, filter=inside):
        yield from batch.to_pylist()


def without_rejected(conn: psycopg.Connection, rows: list[Business]) -> list[Business]:
    """Leave out listings whose website failed, unless it changed or that was long ago."""
    rejected = dict(
        conn.execute(
            "select source_id, websites from public.rejected_listings"
            " where rejected_at > now() - make_interval(days => %s)",
            (RETRY_REJECTED_DAYS,),
        ).fetchall()
    )
    return [row for row in rows if rejected.get(row.source_id) != row.websites]


def save(conn: psycopg.Connection, metro: str, release: str, rows: list[Business]) -> int:
    """Upsert the rows and return how many other listings were deleted."""
    columns = ", ".join(FIELDS)
    updates = ", ".join(f"{f} = excluded.{f}" for f in FIELDS if f != "source_id")
    current = ", ".join(f"b.{f}" for f in FIELDS)
    latest = ", ".join(f"excluded.{f}" for f in FIELDS)
    in_metro = "city_slug in (select slug from public.cities where metro_slug = %(metro)s)"
    params = {"metro": metro, "release": release}
    with conn.transaction(), conn.cursor() as cur:
        active = cur.execute(
            "select count(*) from public.businesses"
            f" where source = 'overture' and is_active and {in_metro}",
            params,
        ).fetchone()[0]
        if not rows or len(rows) < active / 2:
            raise SystemExit(
                f"Refusing to load: {len(rows)} listings would replace {active}. "
                "The source looks incomplete."
            )
        cur.execute(
            "create temp table incoming on commit drop as"
            f" select {columns} from public.businesses with no data"
        )
        with cur.copy(f"copy incoming ({columns}) from stdin") as copy:
            for row in rows:
                copy.write_row(astuple(row))
        cur.execute(
            f"insert into public.businesses as b (source, source_release, {columns})"
            f" select 'overture', %(release)s, {columns} from incoming"
            f" on conflict (source, source_id) do update set {updates},"
            " source_release = excluded.source_release, is_active = true, updated_at = now(),"
            # What we learned from the old website says nothing about a new one.
            " website_status = case when b.websites = excluded.websites then b.website_status end,"
            " verified_at = case when b.websites = excluded.websites then b.verified_at end"
            # Skipping unchanged rows keeps the monthly reload from bloating the table.
            f" where not b.is_active or ({current}) is distinct from ({latest})",
            params,
        )
        cur.execute(
            f"delete from public.businesses b where source = 'overture' and {in_metro}"
            " and not exists (select 1 from incoming i where i.source_id = b.source_id)",
            params,
        )
        deleted = cur.rowcount
    conn.execute("vacuum analyze public.businesses")
    return deleted


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--metro", default="phoenix")
    parser.add_argument(
        "--release", help="Overture release, such as 2026-12-16.0 (default: latest)"
    )
    args = parser.parse_args()

    with psycopg.connect(os.environ["SUPABASE_DB_URL"], autocommit=True) as conn:
        bbox = conn.execute(
            "select min_lon, min_lat, max_lon, max_lat from public.metros where slug = %s",
            (args.metro,),
        ).fetchone()
        if bbox is None:
            raise SystemExit(f"Unknown metro: {args.metro}")
        city_by_name = {
            (spelling.lower(), state): slug
            for slug, name, state, aliases in conn.execute(
                "select slug, name, state, aliases from public.cities where metro_slug = %s",
                (args.metro,),
            )
            for spelling in (name, *aliases)
        }
        bucket = open_bucket()
        release = args.release or latest_release(bucket)
        rows, outcomes = select_businesses(
            read_places(bucket, release, bbox), city_by_name, date.fromisoformat(release[:10])
        )
        outcomes["loaded"] = len(kept := without_rejected(conn, rows))
        outcomes["website failed before"] = len(rows) - len(kept)
        deleted = save(conn, args.metro, release, kept)
    print(json.dumps({"release": release, **outcomes, "deleted": deleted}, indent=2))


if __name__ == "__main__":
    main()
