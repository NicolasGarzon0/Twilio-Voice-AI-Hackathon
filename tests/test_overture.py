import pytest

from offline_commerce.ingest.overture import save, to_business

CITIES = {("tempe", "AZ"): "tempe-az"}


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
        **changes,
    }


def test_keeps_what_the_agent_needs():
    business, _ = to_business(place(), CITIES)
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
        ({"confidence": 0.2}, "low confidence"),
        ({"addresses": [{"locality": "Tempe", "region": "US-CA"}]}, "outside listed cities"),
        ({"addresses": None}, "outside listed cities"),
        ({"phones": None}, "no way to contact"),
    ],
)
def test_skips_places_the_agent_cannot_use(changes, reason):
    assert to_business(place(**changes), CITIES) == (None, reason)


def test_reload_updates_and_retires_listings(db):
    db.execute("insert into metros values ('test', 'Test', 0, 0, 1, 1) on conflict do nothing")
    db.execute(
        "insert into cities (slug, name, state, metro_slug, lat, lon)"
        " values ('test-zz', 'Test', 'ZZ', 'test', 0.5, 0.5) on conflict do nothing"
    )

    def load(*names: str) -> int:
        cities = {("tempe", "AZ"): "test-zz"}
        places = [place(id=f"test-{n[0]}", names={"primary": n}) for n in names]
        return save(db, "test", "r", [to_business(p, cities)[0] for p in places])

    def listed() -> list[tuple]:
        query = "select name, is_active from businesses where city_slug = 'test-zz' order by name"
        return db.execute(query).fetchall()

    try:
        assert load("Apple", "Bread") == 0
        assert load("Apple Two") == 1
        assert listed() == [("Apple Two", True), ("Bread", False)]
        assert load("Apple Two", "Bread") == 0
        assert listed() == [("Apple Two", True), ("Bread", True)]
        with pytest.raises(SystemExit, match="looks incomplete"):
            load()
    finally:
        db.execute("delete from businesses where city_slug = 'test-zz'")
        db.execute("delete from cities where slug = 'test-zz'")
        db.execute("delete from metros where slug = 'test'")
