from datetime import date

import pytest

from offline_commerce.ingest.overture import (
    mark_chains,
    save,
    select_businesses,
    to_business,
    without_rejected,
)

CITIES = {("tempe", "AZ"): "tempe-az"}
TODAY = date(2026, 12, 16)


def source(dataset: str, updated: str) -> dict:
    return {"dataset": dataset, "update_time": f"{updated}T00:00:00Z"}


def place(**changes) -> dict:
    return {
        "id": "1",
        "names": {"primary": " Dana's Bakery "},
        "taxonomy": {
            "hierarchy": ["shopping", "food_and_beverage_store", "bakery"],
            "alternates": ["custom_cakes_shop"],
        },
        "basic_category": "bakery",
        "addresses": [
            {"freeform": "1 Mill Ave", "locality": "TEMPE", "region": "US-AZ", "postcode": "85281"}
        ],
        "phones": ["+16025550100", "911"],
        "emails": None,
        "websites": None,
        "socials": None,
        "brand": None,
        "confidence": 0.9,
        "operating_status": "open",
        "bbox": {"xmin": -111.9, "ymin": 33.4},
        "sources": [source("meta", "2026-12-07")],
        **changes,
    }


def test_keeps_what_the_agent_needs():
    business, _ = to_business(place(), CITIES, TODAY)
    assert business.name == "Dana's Bakery"
    assert business.city_slug == "tempe-az"
    assert business.phones == ["+16025550100"]
    assert business.category == "bakery"
    assert business.category_terms == "bakery custom cakes shop"
    assert not business.is_chain


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"operating_status": "permanently_closed"}, "closed"),
        ({"taxonomy": None}, "no name or category"),
        ({"taxonomy": {"hierarchy": ["geographic_entities", "mountain"]}}, "not a business"),
        ({"operating_status": None}, "not known to be open"),
        ({"confidence": 0.7}, "low confidence"),
        ({"addresses": [{"locality": "Tempe", "region": "US-CA"}]}, "outside listed cities"),
        ({"addresses": None}, "outside listed cities"),
        ({"phones": None, "emails": ["a@a.example"]}, "no phone"),
        ({"sources": [source("Microsoft", "2014-03-23")]}, "stale record"),
    ],
)
def test_skips_places_the_agent_cannot_use(changes, reason):
    assert to_business(place(**changes), CITIES, TODAY) == (None, reason)


def test_blank_websites_are_dropped():
    business, _ = to_business(place(websites=["", " "]), CITIES, TODAY)
    assert business.websites == []


def test_every_branch_of_a_chain_is_marked():
    def shop(name, category="tire_shop", brand=None):
        changes = {"names": {"primary": name}, "brand": brand}
        taxonomy = {"hierarchy": ["shopping", category]}
        return to_business(place(**changes, taxonomy=taxonomy), CITIES, TODAY)[0]

    rows = [
        shop("Crumbl", brand={"names": {"primary": "Crumbl"}}),
        shop("Crumbl - Tempe", "bakery"),
        *[shop("Big Brand Tire")] * 6,
        shop("Big Brand"),
        shop("Big Brand Tire of Mesa"),
        shop("Big Brand Tire Swings", "playground"),
        *[shop("Dana's Tires")] * 3,
    ]
    marked = {row.name for row in mark_chains(rows) if row.is_chain}
    assert marked == {
        "Crumbl", "Crumbl - Tempe", "Big Brand Tire", "Big Brand", "Big Brand Tire of Mesa"
    }  # fmt: skip


def test_repeats_and_closed_twins_are_dropped():
    elsewhere = {"xmin": -111.8, "ymin": 33.5}
    rows, outcomes = select_businesses(
        [
            place(id="best", confidence=0.99),
            place(id="repeat", names={"primary": "Danas Bakery LLC"}),
            place(id="other branch", bbox=elsewhere),
            place(id="other shop", names={"primary": "Mill Florist"}),
            place(id="twin", names={"primary": "Old Diner"}, phones=["+16025550199"]),
            place(
                id="closed twin",
                names={"primary": "Old Diner"},
                phones=["+16025550199"],
                operating_status="permanently_closed",
            ),
        ],
        CITIES,
        TODAY,
    )
    assert {r.source_id for r in rows} == {"best", "other branch", "other shop"}
    assert outcomes == {"closed": 1, "also listed as closed": 1, "duplicate": 1, "loaded": 3}


def test_rejected_listings_stay_out_until_something_changes(db):
    [same, moved] = [
        to_business(place(id="rejected", websites=[url]), CITIES, TODAY)[0]
        for url in ("http://old.example", "http://new.example")
    ]
    db.execute(
        "insert into rejected_listings values ('rejected', '{http://old.example}', 'gone', now())"
    )
    try:
        assert without_rejected(db, [same]) == []
        assert without_rejected(db, [moved]) == [moved]
        db.execute("update rejected_listings set rejected_at = now() - interval '181 days'")
        assert without_rejected(db, [same]) == [same]
    finally:
        db.execute("delete from rejected_listings where source_id = 'rejected'")


def test_reload_updates_and_deletes_listings(db):
    db.execute("insert into metros values ('test', 'Test', 0, 0, 1, 1) on conflict do nothing")
    db.execute(
        "insert into cities (slug, name, state, metro_slug, lat, lon)"
        " values ('test-zz', 'Test', 'ZZ', 'test', 0.5, 0.5) on conflict do nothing"
    )

    def load(*names: str) -> int:
        cities = {("tempe", "AZ"): "test-zz"}
        places = [place(id=f"test-{n[0]}", names={"primary": n}) for n in names]
        return save(db, "test", "r", [to_business(p, cities, TODAY)[0] for p in places])

    def listed() -> list[tuple]:
        query = "select name, is_active from businesses where city_slug = 'test-zz' order by name"
        return db.execute(query).fetchall()

    try:
        assert load("Apple", "Bread") == 0
        assert load("Apple Two") == 1
        assert listed() == [("Apple Two", True)]
        assert load("Apple Two", "Bread") == 0
        assert listed() == [("Apple Two", True), ("Bread", True)]
        with pytest.raises(SystemExit, match="looks incomplete"):
            load()
    finally:
        db.execute("delete from businesses where city_slug = 'test-zz'")
        db.execute("delete from cities where slug = 'test-zz'")
        db.execute("delete from metros where slug = 'test'")
