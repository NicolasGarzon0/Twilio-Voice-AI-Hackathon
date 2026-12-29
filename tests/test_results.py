"""Comparing offers and saying what to do next. Plain functions, so no calls are needed."""

from datetime import UTC, datetime, timedelta

import pytest

from offline_commerce.agent.results import compare, next_step, next_steps

FRIDAY = {"item": "a cake", "needed_by": "Friday at noon", "budget": 50}


def contact(business, outcome="quoted", order=None, status="finished", **quote):
    terms = {
        "quote_id": f"00000000-0000-0000-0000-{abs(hash((business, outcome))) % 10**12:012}",
        "price": 40,
        "price_details": None,
        "ready_by": "Friday at 10",
        "conditions": None,
        "deposit": "None",
        "meets_deadline": True,
        "open_questions": [],
        "created_at": datetime.now(UTC).isoformat(),
    }
    has_quote = outcome in ("quoted", "follow_up", "changed", "ordered")
    return {
        "business_id": None,
        "business_name": business,
        "status": status,
        "outcome": outcome,
        "order": order,
        "quotes": {**terms, **quote} if has_quote else None,
    }


def suggested(comparison):
    return next(
        (o.business for o in comparison.offers if o.quote_id == comparison.suggested_quote_id), None
    )


def test_the_cheapest_offer_that_is_ready_in_time_is_suggested():
    comparison = compare(
        FRIDAY,
        [
            contact("Late", price=20, meets_deadline=False),
            contact("Dear", price=45),
            contact("Fair", price=30),
        ],
    )
    assert [offer.business for offer in comparison.offers] == ["Late", "Dear", "Fair"]
    assert suggested(comparison) == "Fair"
    assert comparison.suggestion == "Fair: the lowest price that is ready in time, at $30."


def test_a_cheaper_offer_that_is_late_is_not_hidden():
    comparison = compare(
        FRIDAY,
        [contact("Late", price=20, meets_deadline=False), contact("A", meets_deadline=None)],
    )
    assert "the lowest price that may be ready in time, at $40" in comparison.suggestion


def test_a_known_ready_time_beats_a_lower_price_without_one():
    comparison = compare(
        FRIDAY,
        [contact("Vague", price=20, ready_by=None, meets_deadline=None), contact("Sure", price=30)],
    )
    assert suggested(comparison) == "Sure"
    assert comparison.offers[0].missing == ["when it would be ready"]


def test_without_a_deadline_the_lowest_price_wins():
    comparison = compare(
        {"item": "a cake", "needed_by": None, "budget": None},
        [contact("A", price=30, meets_deadline=None), contact("B", price=20, meets_deadline=None)],
    )
    assert comparison.suggestion == "B: the lowest price, at $20."
    assert comparison.offers[1].missing == []


def test_equal_prices_go_to_the_offer_with_fewer_open_points():
    comparison = compare(
        FRIDAY, [contact("A", deposit=None, open_questions=["the flavor"]), contact("B")]
    )
    assert comparison.offers[0].missing == ["whether there is a deposit", "the flavor"]
    assert suggested(comparison) == "B"


def test_the_suggestion_says_what_is_wrong_with_it():
    comparison = compare(
        FRIDAY, [contact("A", price=62.5, meets_deadline=None, deposit="Half up front")]
    )
    assert comparison.offers[0].over_budget_by == 12.5
    assert comparison.suggestion == (
        "A: the only offer that can be ordered now, at $62.50. It is $12.50 over budget. "
        "Still to check: whether it is ready in time."
    )


@pytest.mark.parametrize(
    ("offer", "why"),
    [
        (contact("A", meets_deadline=False), "Nobody can have it ready in time"),
        (contact("A", price=None, price_details="$30 to $50"), "Nobody gave one total price"),
        (contact("A", "follow_up"), "Nobody has made an offer that can be ordered"),
    ],
)
def test_no_suggestion_without_a_good_offer(offer, why):
    comparison = compare(FRIDAY, [offer])
    assert comparison.suggested_quote_id is None
    assert why in comparison.suggestion


def test_an_offer_that_is_not_firm_cannot_be_ordered():
    [offer] = compare(FRIDAY, [contact("A", "follow_up", price=None)]).offers
    assert offer.quote_id is None
    assert offer.missing == ["a firm yes", "the total price"]


def test_nothing_is_suggested_while_a_call_is_going_on():
    calls = [contact("A"), contact("B", None, status="active")]
    comparison = compare(FRIDAY, calls)
    assert len(comparison.offers) == 1
    assert (comparison.suggested_quote_id, comparison.suggestion) == (None, None)


def test_a_later_call_replaces_or_removes_an_offer():
    order = {"approved_price": 40}
    [offer] = compare(FRIDAY, [contact("A"), contact("A", "changed", order=order, price=45)]).offers
    assert offer.price == 45
    # Nobody picked up, so the first offer still stands.
    assert compare(FRIDAY, [contact("A"), contact("A", "no_answer", order=order)]).offers
    left = compare(FRIDAY, [contact("A"), contact("B"), contact("A", "unavailable", order=order)])
    assert [offer.business for offer in left.offers] == ["B"]


@pytest.mark.parametrize("outcome", ["ordered", "unclear"])
def test_there_is_nothing_to_compare_after_an_order(outcome):
    order = {"approved_price": 40}
    assert compare(FRIDAY, [contact("A"), contact("A", outcome, order=order)]) is None


def test_nothing_to_compare_without_offers():
    assert compare(FRIDAY, [contact("A", "no_answer")]) is None


QUOTE_ENDINGS = (
    "quoted", "unavailable", "follow_up", "declined", "wrong_number",
    "voicemail", "no_answer", "failed", "cancelled",
)  # fmt: skip
ORDER_ENDINGS = (
    "ordered", "changed", "unavailable", "unclear", "declined", "wrong_number",
    "voicemail", "no_answer", "failed", "cancelled",
)  # fmt: skip


def test_every_ending_has_a_next_step():
    for outcome in QUOTE_ENDINGS:
        assert next_step(contact("A", outcome)), outcome
    for outcome in ORDER_ENDINGS:
        step = next_step(contact("A", outcome, order={"approved_price": 40}))
        assert step, outcome
        if outcome not in ("ordered", "unclear"):
            assert "Nothing was ordered" in step, outcome
    assert next_step(contact("A", None, status="active")) is None


def test_an_expired_offer_cannot_be_picked_or_ordered():
    long_ago = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    old = contact("Old", price=20, created_at=long_ago)
    comparison = compare(FRIDAY, [old, contact("New")])
    assert comparison.offers[0].quote_id is None
    assert comparison.offers[0].missing == ["a new quote, because this one expired"]
    assert suggested(comparison) == "New"
    assert next_step(old) == "This quote expired. Have Old called again for a new one."


def test_only_the_latest_call_to_a_business_has_a_next_step():
    order = {"approved_price": 40}
    tried = [contact("A"), contact("B"), contact("A", "no_answer", order=order)]
    first, other, last = next_steps(tried)
    assert first is None and "order it at $40" in other and "Try the order again" in last
    ordering = [contact("A"), contact("A", None, order=order, status="active")]
    assert next_steps(ordering) == [None, None]
    # With an order placed, nothing else should invite another.
    placed = [contact("A"), contact("B"), contact("A", "ordered", order=order)]
    first, other, last = next_steps(placed)
    assert (first, other) == (None, None) and "order is placed" in last


@pytest.mark.parametrize(
    ("ended", "step"),
    [
        (contact("A"), "order it at $40"),
        (contact("A", price=None, price_details="$30 to $50"), "most you would pay"),
        (contact("A", meets_deadline=False), "not be ready in time"),
        (
            contact("A", "changed", order={"approved_price": 40}, price=45),
            "$45 instead of the $40 you approved",
        ),
        (
            contact("A", "changed", order={"approved_price": 40}, ready_by="Monday"),
            "terms changed",
        ),
        (contact("A", "unclear", order={"approved_price": 40}), "Ask A whether it has the order"),
    ],
)
def test_the_next_step_fits_the_offer(ended, step):
    assert step in next_step(ended)


def test_what_the_customer_already_agreed_to_is_said():
    vanilla = contact("A", offered_instead="vanilla cake")
    asked = "They only have vanilla. Is that fine?"
    vanilla["questions"] = [
        {"body": asked, "answer": "Vanilla is fine"},
        {"body": "Any writing?", "answer": None},
    ]
    said = f'During the call you were asked "{asked}" and answered "Vanilla is fine".'
    comparison = compare(FRIDAY, [vanilla])
    assert said in comparison.suggestion and said in next_step(vanilla)
    assert "Any writing?" not in next_step(vanilla)
    assert "order it at $40" in next_step(vanilla)
