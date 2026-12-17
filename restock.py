"""Predictive restocking: how many days until I probably need an item again.

Pure Python, no database and no Flask, so it can be tested and
benchmarked on its own (see tests/test_restock.py and
benchmarks/restock_benchmark.py). services.py feeds it purchase dates.

How it works:
1. Take the DAYS I bought the item on (two purchases on one day = one day).
2. Work out the gaps between consecutive days, e.g. 7, 6, 8, 21, 7.
3. Turn the gaps into one "usual gap". Four ways are compared:
   - mean:     the plain average. One holiday (that 21) pulls it up for good.
   - median:   the middle gap when sorted. Ignores a few odd gaps, but
               needs several gaps before it notices a change of habit.
   - weighted: an average where recent gaps count more (the newest gap
               weight 4, the one before 3, then 2, then 1, then nothing).
               Follows a change of habit quickly, but one odd gap still
               moves it.
   - recent median: the median of only the last 5 gaps. One or two odd
               gaps can't move it, and an old habit stops counting after
               a few purchases. This is the one the app uses.
4. The item is "probably running low" once the days since the last
   purchase reach the usual gap.

Which one the app uses (DEFAULT_METHOD) was chosen with the benchmark;
see ALGORITHMS.md for the numbers.
"""

# How many of the latest gaps the weighted methods look at. Older habits
# stop counting after this many purchases.
RECENT_GAPS = 4

# How many of the latest gaps the recent median looks at. An odd number,
# so the median is one real gap; 5 means two odd gaps among them are ignored.
RECENT_MEDIAN_GAPS = 5


def distinct_days(moments):
    """Sorted, distinct calendar days from datetimes (or dates)."""
    days = set()
    for moment in moments:
        days.add(moment.date() if hasattr(moment, "date") else moment)
    return sorted(days)


def gaps_between(days):
    """Whole days between consecutive purchase days: [d1-d0, d2-d1, ...]."""
    return [(later - earlier).days for earlier, later in zip(days, days[1:])]


def mean_gap(gaps):
    return sum(gaps) / len(gaps)


def median_gap(gaps):
    ordered = sorted(gaps)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2


def weighted_gap(gaps):
    """Average of the last RECENT_GAPS gaps, the newest counting most (4, 3, 2, 1)."""
    recent = gaps[-RECENT_GAPS:]
    weights = range(1, len(recent) + 1)  # oldest of them 1 ... newest len(recent)
    return sum(gap * weight for gap, weight in zip(recent, weights)) / sum(weights)


def recent_median_gap(gaps):
    """Median of only the last RECENT_MEDIAN_GAPS gaps.

    Like the median, one odd gap among them can't move it; unlike the
    median of ALL gaps, an old habit stops counting after a few purchases.
    """
    return median_gap(gaps[-RECENT_MEDIAN_GAPS:])


METHODS = {
    "mean": mean_gap,
    "median": median_gap,
    "weighted": weighted_gap,
    "recent median": recent_median_gap,
}

# Chosen with benchmarks/restock_benchmark.py (see ALGORITHMS.md).
# Lowest average error over all the simulated habits (about 1.75 days),
# and close to the best on each one.
DEFAULT_METHOD = "recent median"


def usual_gap(days, method=DEFAULT_METHOD):
    """The usual number of days between purchases, or None if unknown.

    days: sorted distinct purchase days. With fewer than two there's no gap
    at all, so no guess: one purchase says nothing about how often.
    """
    gaps = gaps_between(days)
    if not gaps:
        return None
    return METHODS[method](gaps)


def restock_estimate(days, today, method=DEFAULT_METHOD):
    """How a staple's buying rhythm compares with today, or None if unknown.

    Returns {"usual_days": 7.0, "days_since_last": 9, "is_due": True}.
    """
    usual_days = usual_gap(days, method)
    if usual_days is None:
        return None
    days_since_last = (today - days[-1]).days
    return {
        "usual_days": usual_days,
        "days_since_last": days_since_last,
        # "Due" once the usual gap has passed. (A purchase dated after today,
        # say from a wrong clock, gives a negative number: never due.)
        "is_due": days_since_last >= usual_days,
    }
