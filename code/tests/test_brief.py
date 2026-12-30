"""Dates, as the agent understands and says them."""

from datetime import UTC, date, datetime

import pytest

from offline_commerce.agent import brief
from offline_commerce.agent.brief import Brief, FollowUp, Order, named_day, without_year

TODAY = date(2026, 12, 29)


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("Saturday, January 9 at noon", date(2027, 1, 9)),
        ("Sat Jan. 9th, 2027", date(2027, 1, 9)),
        ("December 31", date(2026, 12, 31)),
        ("between January 5 and January 9", date(2027, 1, 9)),
        ("Saturday at noon", None),
        ("February 30", None),
        (None, None),
    ],
)
def test_the_day_asked_for_is_found(text, day):
    assert named_day(text, TODAY) == day


def test_the_year_is_left_out():
    assert without_year("Saturday, January 9, 2027 at 11 AM") == "Saturday, January 9 at 11 AM"
    assert without_year("Friday at 10") == "Friday at 10" and without_year(None) is None


@pytest.fixture
def december_29(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # Still December 29 in Phoenix.
            return datetime(2026, 12, 30, 2, tzinfo=UTC)

    monkeypatch.setattr(brief, "datetime", Clock)


def test_a_bare_weekday_means_the_date_asked_for(december_29):
    weekdays = Brief("Shop", "Dana", "cupcakes", needed_by="Saturday, January 9 at noon").weekdays
    assert "Saturday is January 9; Friday is January 8;" in weekdays
    assert "January 2" not in weekdays
    # Days that have passed are never meant.
    soon = Brief("Shop", "Dana", "cupcakes", needed_by="Wednesday December 30").weekdays
    assert "Wednesday is December 30; Tuesday is December 29." in soon
    assert Brief("Shop", "Dana", "cupcakes", needed_by="this weekend").weekdays == ""


def test_a_changed_pickup_moves_the_weekdays(december_29):
    order = Order(48, ready_by="Friday, January 8, 2027 at 10")
    asked = FollowUp("change", "Pick up Saturday, January 16 at 10 AM", order)
    moved = Brief("Shop", "Dana", "cupcakes", needed_by="January 8", follow_up=asked)
    assert "Saturday is January 16" in moved.weekdays
    assert "Ready: Friday, January 8 at 10" in asked.terms
