"""Unit tests for restock.py (predictive restocking). No database."""

from datetime import date, datetime, timedelta

import pytest

from restock import (
    distinct_days,
    gaps_between,
    mean_gap,
    median_gap,
    recent_median_gap,
    restock_estimate,
    usual_gap,
    weighted_gap,
)


def days_with_gaps(*gaps, start=date(2026, 1, 1)):
    days = [start]
    for gap in gaps:
        days.append(days[-1] + timedelta(days=gap))
    return days


def test_same_day_purchases_count_once():
    morning = datetime(2026, 3, 1, 9)
    evening = datetime(2026, 3, 1, 19)
    assert distinct_days([evening, morning, datetime(2026, 3, 8, 9)]) == [date(2026, 3, 1), date(2026, 3, 8)]


def test_gaps():
    assert gaps_between(days_with_gaps(7, 6, 8)) == [7, 6, 8]
    assert gaps_between([]) == [] and gaps_between([date(2026, 1, 1)]) == []


@pytest.mark.parametrize("days", [[], [date(2026, 1, 1)]])
def test_no_prediction_from_fewer_than_two_days(days):
    assert usual_gap(days) is None
    assert restock_estimate(days, date(2026, 6, 1)) is None


def test_two_days_give_their_one_gap():
    assert usual_gap(days_with_gaps(9)) == 9


def test_the_four_methods_on_a_worked_example():
    gaps = [7, 7, 21, 7]  # weekly, with one holiday
    assert mean_gap(gaps) == 10.5
    assert median_gap(gaps) == 7.0
    assert weighted_gap(gaps) == pytest.approx((7 * 1 + 7 * 2 + 21 * 3 + 7 * 4) / 10)  # 11.2
    assert recent_median_gap(gaps) == 7.0


def test_one_holiday_does_not_stretch_the_rhythm():
    days = days_with_gaps(7, 7, 7, 21, 7, 7)
    assert usual_gap(days) == 7.0
    assert usual_gap(days, method="mean") == pytest.approx(56 / 6)


def test_next_day_top_up_does_not_halve_the_rhythm():
    days = days_with_gaps(7, 7, 1, 6, 7)
    assert usual_gap(days) == 7.0


def test_habit_change_is_followed_within_a_few_purchases():
    days = days_with_gaps(14, 14, 14, 14, 14, 7, 7, 7)
    assert usual_gap(days) == 7.0
    assert usual_gap(days, method="median") == 14.0  # the all-time median lags behind


def test_only_the_last_five_gaps_count():
    assert recent_median_gap([30, 30, 30, 2, 3, 4, 5, 6]) == 4.0


def test_due_once_the_usual_gap_has_passed():
    days = days_with_gaps(7, 7)
    last = days[-1]
    assert restock_estimate(days, last + timedelta(days=6))["is_due"] is False
    estimate = restock_estimate(days, last + timedelta(days=7))
    assert estimate == {"usual_days": 7.0, "days_since_last": 7, "is_due": True}


def test_purchase_dated_in_the_future_is_never_due():
    days = days_with_gaps(7, 7)
    assert restock_estimate(days, days[-1] - timedelta(days=3))["is_due"] is False
