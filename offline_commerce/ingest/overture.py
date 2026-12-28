"""Load a metro's businesses from Overture Maps into the database.

    uv run --group ingest python -m offline_commerce.ingest.overture --metro phoenix

Overture is an open dataset of places published monthly on public S3, so this
needs no API key. Re-running is safe: rows are updated in place, and listings
that disappeared from the source are marked inactive rather than deleted.
"""

import argparse
import json
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import astuple, dataclass, fields

import psycopg
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.fs as fs

BUCKET = "overturemaps-us-west-2"
COLUMNS = [
    "id", "names", "taxonomy", "basic_category", "addresses", "phones", "emails",
    "websites", "socials", "brand", "confidence", "operating_status", "bbox",
]  # fmt: skip
MIN_CONFIDENCE = 0.5
# Places nobody buys from: parks, churches, courthouses, mountains.
EXCLUDED_ROOTS = {"community_and_government", "cultural_and_historic", "geographic_entities"}
US_PHONE = re.compile(r"\+1[2-9]\d{9}")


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


def to_business(
    place: dict, city_by_name: dict[tuple[str, str], str]
) -> tuple[Business | None, str]:
    """Return a business, or None with the reason the place was skipped."""
    taxonomy = place["taxonomy"] or {}
    hierarchy = taxonomy.get("hierarchy") or []
    name = ((place["names"] or {}).get("primary") or "").strip()
    address = (place["addresses"] or [{}])[0]
    state = (address.get("region") or "").removeprefix("US-")
    city = city_by_name.get(((address.get("locality") or "").strip().lower(), state))
    phones = [p for p in place["phones"] or [] if US_PHONE.fullmatch(p)]

    if place["operating_status"] in ("permanently_closed", "temporarily_closed"):
        return None, "closed"
    if not name or not hierarchy:
        return None, "no name or category"
    if hierarchy[0] in EXCLUDED_ROOTS:
        return None, "not a business"
    if place["confidence"] is None or place["confidence"] < MIN_CONFIDENCE:
        return None, "low confidence"
    if city is None:
        return None, "outside listed cities"
    if not (phones or place["emails"] or place["websites"]):
        return None, "no way to contact"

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
        emails=place["emails"] or [],
        websites=place["websites"] or [],
        socials=place["socials"] or [],
        is_chain=bool(brand.get("wikidata") or (brand.get("names") or {}).get("primary")),
        confidence=place["confidence"],
    ), "loaded"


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


def save(conn: psycopg.Connection, metro: str, release: str, rows: list[Business]) -> int:
    """Upsert the rows and return how many vanished listings were retired."""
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
            " source_release = excluded.source_release, is_active = true, updated_at = now()"
            # Skipping unchanged rows keeps the monthly reload from bloating the table.
            f" where not b.is_active or ({current}) is distinct from ({latest})",
            params,
        )
        cur.execute(
            "update public.businesses b set is_active = false, updated_at = now()"
            f" where source = 'overture' and is_active and {in_metro}"
            " and not exists (select 1 from incoming i where i.source_id = b.source_id)",
            params,
        )
        retired = cur.rowcount
    conn.execute("analyze public.businesses")
    return retired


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
        outcomes: Counter[str] = Counter()
        rows = []
        for place in read_places(bucket, release, bbox):
            business, outcome = to_business(place, city_by_name)
            outcomes[outcome] += 1
            if business:
                rows.append(business)
        retired = save(conn, args.metro, release, rows)
    print(json.dumps({"release": release, **outcomes, "retired": retired}, indent=2))


if __name__ == "__main__":
    main()
