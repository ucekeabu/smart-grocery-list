"""Benchmark: how well does each way of ordering the Trip list match the
order I actually walk a store?

Run it from the grocery-app folder:

    python benchmarks/route_benchmark.py

It prints a Markdown table (the one in ALGORITHMS.md came from this).
Everything is simulated with fixed random seeds, so every run prints the
same numbers.

IMPORTANT: the store layouts below are made up ("synthetic") and labelled
that way. There is no real store map in this app, so "walking distance"
here means distance along a made-up one-dimensional path: each place on
the shopper's true route is one step further along. It measures how much
an order makes you walk back and forth on THESE test layouts, not metres
in a real store.

Methods compared:
- unordered:   the list in the order I typed it (here: a random order).
- static:      numbered aisles in number order, then sections in the
               usual category order (what the app does before learning).
- running avg: the Stage 4 method (each section's average position just
               after the place before it). Kept here only for comparison.
- adaptive:    route_order.learn_route (pairwise votes, newer trips count
               more, static order only settles ties).
"""

import itertools
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from route_order import best_order, broken_votes, count_votes, first_visits, learn_route  # noqa: E402

# The usual category order, as in services.CATEGORIES. Copied so the
# benchmark doesn't need Flask or a database.
CATEGORY_ORDER = ["Produce", "Dairy", "Meat", "Frozen", "Bakery", "Pantry",
                  "Snacks", "Drinks", "Household", "Personal Care", "Other"]

SEEDS = range(20)          # 20 simulated shoppers per layout (used to choose the fade)
FRESH_SEEDS = range(20, 40)  # not used when choosing: the fair check
TRIPS_PER_SHOPPER = 40
FIRST_TESTED_TRIP = 3      # predictions start once 3 trips are known


# ---------------------------------------------------------------------------
# Synthetic layouts: each is the TRUE walking order of one made-up store.
# ---------------------------------------------------------------------------

def aisles(numbers):
    return [f"Aisle {n}" for n in numbers]


LAYOUTS = {
    "A. Numbered aisles, walked 1 to 12 (synthetic)":
        ["Produce", "Bakery"] + aisles(range(1, 13)) + ["Meat", "Dairy", "Frozen"],
    "B. Numbered aisles, walked 12 down to 1 (synthetic)":
        ["Produce", "Frozen"] + aisles(range(12, 0, -1)) + ["Dairy", "Bakery"],
    "C. Named sections only, not in category order (synthetic)":
        ["Front", "Bakery", "Produce", "Deli", "Meat", "Back wall", "Dairy", "Frozen", "Checkout area"],
}
# D: the store is rearranged halfway through my trips.
REARRANGED_BEFORE = LAYOUTS["A. Numbered aisles, walked 1 to 12 (synthetic)"]
REARRANGED_AFTER = ["Dairy", "Meat"] + aisles(range(12, 0, -1)) + ["Bakery", "Produce", "Frozen"]
REARRANGED_NAME = "D. Store rearranged after trip 20 (synthetic)"


def static_order(places):
    """Aisles by number, then category-named sections, then other labels A-Z."""
    def key(place):
        if place.startswith("Aisle "):
            return (0, int(place.split()[1]), "")
        if place in CATEGORY_ORDER:
            return (1, CATEGORY_ORDER.index(place), "")
        return (2, 0, place.casefold())
    return sorted(places, key=key)


# ---------------------------------------------------------------------------
# The simulated shopper
# ---------------------------------------------------------------------------

def simulate_trip(true_route, rng):
    """One trip: which places I need, and the order I checked them off.

    Like real trips, many are small (1-3 places), and the walk isn't
    perfect: sometimes two neighbouring places are swapped (a detour), and
    sometimes I go back for a forgotten item at the end.
    """
    if rng.random() < 0.3:
        size = rng.randint(1, 3)
    else:
        size = rng.randint(4, min(10, len(true_route)))
    needed = set(rng.sample(true_route, size))
    walk = [place for place in true_route if place in needed]
    if len(walk) >= 2 and rng.random() < 0.2:
        i = rng.randrange(len(walk) - 1)
        walk[i], walk[i + 1] = walk[i + 1], walk[i]
    if len(walk) >= 3 and rng.random() < 0.15:
        # Forgot something early on and only remembered at the end: the
        # place is checked off last, so its FIRST visit looks late.
        walk.append(walk.pop(rng.randrange(len(walk) - 1)))
    return needed, walk


# ---------------------------------------------------------------------------
# The Stage 4 method, re-implemented here for comparison
# ---------------------------------------------------------------------------

def running_average_order(trips, places):
    positions, counts = {}, {}
    for trip in trips:
        previous = None
        for place in first_visits(trip):
            if place.startswith("Aisle "):
                previous = float(place.split()[1])
                continue
            observed = 0.0 if previous is None else previous + 0.5
            total = positions.get(place, 0.0) * counts.get(place, 0) + observed
            counts[place] = counts.get(place, 0) + 1
            positions[place] = total / counts[place]
            previous = observed

    def key(place):
        if place.startswith("Aisle "):
            return (float(place.split()[1]), 0, "")
        if place in positions:
            return (positions[place], 1, place)
        if place in CATEGORY_ORDER:
            return (1000.0 + CATEGORY_ORDER.index(place), 1, place)
        return (2000.0, 1, place.casefold())
    return sorted(places, key=key)


# ---------------------------------------------------------------------------
# Measuring an order against the true route
# ---------------------------------------------------------------------------

def pairs_in_right_order(order, true_route):
    """Share of pairs of places the order puts the same way round as the store."""
    position = {place: i for i, place in enumerate(true_route)}
    right = total = 0
    for i, earlier in enumerate(order):
        for later in order[i + 1:]:
            total += 1
            right += position[earlier] < position[later]
    return right, total


def walk_backs(order, true_route):
    """How many times following the list sends me back the way I came."""
    position = {place: i for i, place in enumerate(true_route)}
    return sum(1 for a, b in zip(order, order[1:]) if position[b] < position[a])


def extra_walking(order, true_route):
    """Steps walked beyond the shortest possible, on the synthetic 1-D path.

    Start at the entrance (position 0), visit the places in list order,
    end at the far end of the path. The shortest possible walk is straight
    through: len(true_route) - 1 steps.
    """
    position = {place: i for i, place in enumerate(true_route)}
    end = len(true_route) - 1
    here, walked = 0, 0
    for place in order:
        walked += abs(position[place] - here)
        here = position[place]
    walked += end - here
    return walked - end


METHODS = ["unordered", "static", "running avg", "adaptive (fade 1.0)", "adaptive (fade 0.9)", "adaptive (fade 0.7)"]


def predict(method, past_trips, needed, all_places, rng):
    if method == "unordered":
        order = sorted(needed)
        rng.shuffle(order)
        return order
    if method == "static":
        return static_order(needed)
    if method == "running avg":
        return running_average_order(past_trips, needed)
    fade = float(method.split("fade ")[1].rstrip(")"))
    route = learn_route(past_trips, starting_order=static_order(all_places), fade=fade)
    return [place for place in route if place in needed]


def run_layout(true_route_for_trip, seeds=SEEDS):
    """Chronological test: predict trip t's order using ONLY trips before t."""
    totals = {method: {"right": 0, "pairs": 0, "backs": 0, "extra": 0, "lists": 0} for method in METHODS}
    for seed in seeds:
        rng = random.Random(seed)
        shuffle_rng = random.Random(1000 + seed)
        past = []
        for trip_number in range(TRIPS_PER_SHOPPER):
            true_route = true_route_for_trip(trip_number)
            needed, walk = simulate_trip(true_route, rng)
            if trip_number >= FIRST_TESTED_TRIP and len(needed) >= 2:
                for method in METHODS:
                    order = predict(method, past, needed, true_route, shuffle_rng)
                    right, pairs = pairs_in_right_order(order, true_route)
                    result = totals[method]
                    result["right"] += right
                    result["pairs"] += pairs
                    result["backs"] += walk_backs(order, true_route)
                    result["extra"] += extra_walking(order, true_route)
                    result["lists"] += 1
            past.append(walk)  # only learned from AFTER predicting this trip
    return totals


def main():
    layouts = [(name, (lambda t, route=route: route)) for name, route in LAYOUTS.items()]
    layouts.append((REARRANGED_NAME, lambda t: REARRANGED_BEFORE if t < 20 else REARRANGED_AFTER))

    print(f"{len(SEEDS)} simulated shoppers x {TRIPS_PER_SHOPPER} trips per layout; "
          f"each trip's list is ordered using only the trips before it.\n")
    for name, route_for_trip in layouts:
        totals = run_layout(route_for_trip)
        print(f"### {name}\n")
        print("| Method | Pairs in right order | Walk-backs per list | Extra steps per list |")
        print("|---|---|---|---|")
        for method in METHODS:
            result = totals[method]
            accuracy = 100 * result["right"] / result["pairs"]
            print(f"| {method} | {accuracy:.1f}% | {result['backs'] / result['lists']:.2f} "
                  f"| {result['extra'] / result['lists']:.1f} |")
        print(f"\n({totals['static']['lists']} lists tested)\n")

    print("### Fair check: pairs in right order on fresh shoppers (seeds 20-39)\n")
    print("The fade (0.9) was chosen looking at seeds 0-19; these shoppers played no part.\n")
    print("| Layout | " + " | ".join(METHODS) + " |")
    print("|---|" + "---|" * len(METHODS))
    for name, route_for_trip in layouts:
        totals = run_layout(route_for_trip, FRESH_SEEDS)
        cells = [f"{100 * totals[m]['right'] / totals[m]['pairs']:.1f}%" for m in METHODS]
        print(f"| {name.split('.')[0]} | " + " | ".join(cells) + " |")
    print()
    print_exact_check()


def print_exact_check(cases=300):
    """How often best_order's two quick passes find the order that breaks
    the fewest votes, checked by trying EVERY order (possible only for a
    few places: 7 places = 5,040 orders)."""
    rng = random.Random(7)
    best_found = 0
    extra_when_not = []
    for _ in range(cases):
        places = [f"P{n}" for n in range(rng.randint(4, 7))]
        # 3-8 random, partly contradictory trips over some of the places.
        trips = [rng.sample(places, rng.randint(2, len(places))) for _ in range(rng.randint(3, 8))]
        votes = count_votes(trips)
        quick = broken_votes(best_order(places, votes), votes)
        exact = min(broken_votes(list(order), votes) for order in itertools.permutations(places))
        if quick <= exact + 1e-9:
            best_found += 1
        else:
            extra_when_not.append(quick - exact)
    print("### Exact check of the quick search (random small cases, not a store layout)\n")
    print(f"In {best_found} of {cases} random cases with 4-7 places, best_order found an order "
          "breaking as few votes as the best possible one (found by trying every order).")
    if extra_when_not:
        print(f"In the other {len(extra_when_not)}, it broke on average "
              f"{sum(extra_when_not) / len(extra_when_not):.2f} more vote weight than the best.")
    print()


if __name__ == "__main__":
    main()
