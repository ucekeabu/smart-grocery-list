"""Benchmark: which way of estimating the "usual gap" predicts my next
purchase best?

Run it from the grocery-app folder:

    python benchmarks/restock_benchmark.py

Chronological test, so no prediction ever sees the future: for each
purchase from the 3rd on, each method looks ONLY at the earlier purchase
days, predicts how many days until the next one, and is compared with
what actually happened. The error is in days; MAE = mean absolute error,
the average of |predicted gap - actual gap|.

The shopping histories are SIMULATED (fixed random seeds, so every run
prints the same numbers) and labelled by the habit they imitate. A real
history can be added with --database PATH: the file is opened read-only.

The app's settings (DEFAULT_METHOD, the 5 gaps of "recent median") were
chosen looking at seeds 0-49. So the last table re-runs everything on
seeds 50-99, which played no part in choosing: a fair check that the
choice wasn't just a lucky fit to the first histories.
"""

import argparse
import os
import random
import sqlite3
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from restock import METHODS as APP_METHODS  # noqa: E402
from restock import RECENT_GAPS, distinct_days, gaps_between, median_gap  # noqa: E402


def weighted_median_gap(gaps):
    """Also tried, not used by the app: median of the last RECENT_GAPS gaps
    where a gap with weight w (newest = most) counts w times."""
    repeated = []
    for weight, gap in enumerate(gaps[-RECENT_GAPS:], start=1):
        repeated.extend([gap] * weight)
    return median_gap(repeated)


METHODS = {**APP_METHODS, "weighted median (not used)": weighted_median_gap}

SEEDS = range(50)            # used when choosing the app's settings
FRESH_SEEDS = range(50, 100)  # not used when choosing: the fair check
GAPS = 30                    # gaps per simulated item, so 31 purchase days
START = date(2025, 1, 1)


def steady(rng, every):
    return [every + rng.choice([-1, 0, 0, 1]) for _ in range(GAPS)]


def with_holidays(rng, every):
    """Usually `every` days, but about 1 gap in 8 is a holiday (3x longer)."""
    return [every * 3 if rng.random() < 0.125 else every + rng.choice([-1, 0, 1])
            for _ in range(GAPS)]


def habit_change(rng):
    """Every 14 days, then from purchase 15 on, every 7 (a new baby, say)."""
    return [(14 if i < 15 else 7) + rng.choice([-1, 0, 1]) for i in range(GAPS)]


def top_ups(rng):
    """Weekly, but sometimes buying again the next day (a top-up)."""
    gaps = []
    for _ in range(GAPS):
        if rng.random() < 0.15:
            gaps.extend([1, 6])
        else:
            gaps.append(7 + rng.choice([-1, 0, 1]))
    return gaps[:GAPS]


def irregular(rng):
    return [rng.randint(3, 14) for _ in range(GAPS)]


HABITS = {
    "Steady weekly (simulated)": lambda rng: steady(rng, 7),
    "Steady monthly (simulated)": lambda rng: steady(rng, 30),
    "Weekly with holidays (simulated)": lambda rng: with_holidays(rng, 7),
    "Habit change 14 -> 7 days (simulated)": habit_change,
    "Weekly with next-day top-ups (simulated)": top_ups,
    "Irregular, 3-14 days (simulated)": irregular,
}


def days_from_gaps(gaps):
    days = [START]
    for gap in gaps:
        days.append(days[-1] + timedelta(days=gap))
    return days


def errors_for(days):
    """{method: [abs error, ...]} predicting each gap from earlier days only."""
    errors = {method: [] for method in METHODS}
    gaps = gaps_between(days)
    for known in range(1, len(gaps)):          # need at least one earlier gap
        actual = gaps[known]
        for method, estimate in METHODS.items():
            predicted = estimate(gaps[:known])  # only the past
            errors[method].append(abs(predicted - actual))
    return errors


def mae(values):
    return sum(values) / len(values)


def print_table(title, all_errors, note):
    print(f"### {title}\n")
    print("| Method | MAE (days) |")
    print("|---|---|")
    for method in METHODS:
        print(f"| {method} | {mae(all_errors[method]):.2f} |")
    print(f"\n({note})\n")


def errors_by_habit(seeds):
    """{habit: {method: [errors]}} for these simulated items."""
    results = {}
    for title, make_gaps in HABITS.items():
        all_errors = {method: [] for method in METHODS}
        for seed in seeds:
            days = days_from_gaps(make_gaps(random.Random(seed)))
            for method, values in errors_for(days).items():
                all_errors[method].extend(values)
        results[title] = all_errors
    return results


def print_average_table(title, results):
    """The average of each habit's MAE (every habit counts the same)."""
    print(f"### {title}\n")
    print("| Method | Average MAE over the habits (days) |")
    print("|---|---|")
    for method in METHODS:
        per_habit = [mae(errors[method]) for errors in results.values()]
        print(f"| {method} | {sum(per_habit) / len(per_habit):.3f} |")
    print()


def real_history(path):
    """{item name: sorted distinct days} from a grocery.db, opened read-only."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT item.display_name, purchase_history.purchased_at FROM purchase_history "
            "JOIN item ON item.id = purchase_history.item_id"
        ).fetchall()
    finally:
        connection.close()
    moments = {}
    for name, purchased_at in rows:
        moments.setdefault(name, []).append(date.fromisoformat(purchased_at[:10]))
    return {name: distinct_days(values) for name, values in moments.items()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", help="also test on the purchases in this grocery.db (read-only)")
    arguments = parser.parse_args()

    print(f"{len(SEEDS)} simulated items per habit, {GAPS + 1} purchase days each; "
          "every prediction uses only earlier purchases.\n")
    results = errors_by_habit(SEEDS)
    for title, all_errors in results.items():
        print_table(title, all_errors, f"{len(all_errors['mean'])} predictions")
    print_average_table("Average over the six habits (seeds 0-49)", results)
    print_average_table("Fair check: average on fresh seeds 50-99", errors_by_habit(FRESH_SEEDS))

    if arguments.database:
        histories = real_history(arguments.database)
        all_errors = {method: [] for method in METHODS}
        for days in histories.values():
            for method, values in errors_for(days).items():
                all_errors[method].extend(values)
        count = len(all_errors["mean"])
        if count == 0:
            longest = max((len(days) for days in histories.values()), default=0)
            print("### Real purchase history\n")
            print(f"No predictions possible: {len(histories)} items, at most {longest} distinct "
                  "purchase day(s) each. A prediction needs at least 3 days for one item.\n")
        else:
            print_table("Real purchase history", all_errors, f"{count} predictions")


if __name__ == "__main__":
    main()
