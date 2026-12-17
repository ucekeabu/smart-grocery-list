"""Adaptive shopping route: learn the order I walk through a store.

Pure Python, no database and no Flask, so it can be tested and
benchmarked on its own (see tests/test_route_order.py and
benchmarks/route_benchmark.py). services.py feeds it my past trips.

The idea, in three steps:

1. Every finished trip is a list of places (aisles or sections) in the
   order I checked things off there. A place counts once per trip, at my
   first visit.
2. Each trip "votes" on PAIRS of places: in a trip that went
   Produce -> Aisle 3 -> Back wall, Produce got a vote for being before
   Aisle 3 and before Back wall, and Aisle 3 for being before Back wall.
   A small trip only votes on the places it actually visited, so it can't
   drag one section past everything else (the problem with the old
   running average, where a two-section trip moved Bakery to the front).
3. Find the order that agrees with as many votes as possible. Newer trips
   count a little more (stores rearrange, habits change). A starting
   guess (aisle numbers, then the usual category order) only settles
   TIES, e.g. between places I've never compared, so it can never outvote
   a real trip.

Finding the order that breaks the fewest votes exactly is a hard problem
("minimum feedback arc set"), so step 3 uses two simple, deterministic
passes instead: insert places one at a time where they break the fewest
votes, then swap neighbours while that helps. That isn't guaranteed to
find the very best order, but on small random examples it usually does
(the benchmark checks it against trying every order), and it's fast.

Places are any hashable, sortable values; services.py uses tuples such
as ("aisle", 3) and ("section", "back wall").
"""

# How much more the newest trip counts than the one before it. 0.9 means
# a trip 10 trips ago counts about a third (0.9 ** 10 = 0.35). Chosen with
# the benchmark (see ALGORITHMS.md): 1.0 (no fading) adapted slowly when a
# store was rearranged; 0.7 let one odd trip win too easily.
RECENCY_FADE = 0.9


def first_visits(places):
    """The places of one trip in order, keeping only the first visit to each.

    Coming back to Produce at the end for a forgotten lemon doesn't mean
    Produce is at the end of the store.
    """
    seen = set()
    visits = []
    for place in places:
        if place not in seen:
            seen.add(place)
            visits.append(place)
    return visits


def count_votes(trips, fade=RECENCY_FADE):
    """{(a, b): weight} = how strongly my trips say "a comes before b".

    trips: oldest first. The newest trip has weight 1, the one before it
    `fade`, then fade**2, and so on.
    """
    votes = {}
    newest_index = len(trips) - 1
    for index, trip in enumerate(trips):
        weight = fade ** (newest_index - index)
        visits = first_visits(trip)
        for i, earlier in enumerate(visits):
            for later in visits[i + 1:]:
                votes[(earlier, later)] = votes.get((earlier, later), 0.0) + weight
    return votes


def guess_votes(starting_order):
    """{(a, b): 1} for every pair the starting guess puts in that order."""
    votes = {}
    for i, earlier in enumerate(starting_order):
        for later in starting_order[i + 1:]:
            votes[(earlier, later)] = 1.0
    return votes


def broken_votes(order, votes):
    """Total weight of votes this order goes against (lower is better)."""
    total = 0.0
    for i, earlier in enumerate(order):
        for later in order[i + 1:]:
            total += votes.get((later, earlier), 0.0)
    return total


def _cost_of_inserting(order, place, position, votes):
    """Broken votes involving `place` if it's inserted at `position`."""
    cost = 0.0
    for before in order[:position]:
        cost += votes.get((place, before), 0.0)  # place is after these
    for after in order[position:]:
        cost += votes.get((after, place), 0.0)  # place is before these
    return cost


def _preference(first, second, votes, guess):
    """How strongly to keep `first` before `second`, as a pair that Python
    compares left to right: trip votes first, the guess only on a tie."""
    return (votes.get((first, second), 0.0) - votes.get((second, first), 0.0),
            guess.get((first, second), 0.0) - guess.get((second, first), 0.0))


def best_order(places, votes, guess=None):
    """An order of `places` that breaks as few trip votes as possible.

    guess: votes from the starting guess, used only to settle ties.
    places: in the order to consider them, so the result is always the
        same for the same input.
    """
    guess = guess or {}
    order = []
    for place in places:
        # A (trip cost, guess cost) pair per position: Python compares the
        # trip cost first and only looks at the guess cost on a tie.
        costs = [
            (_cost_of_inserting(order, place, position, votes),
             _cost_of_inserting(order, place, position, guess))
            for position in range(len(order) + 1)
        ]
        cheapest = min(costs)
        # Still tied: the LAST cheapest position, so a place nothing is
        # known about goes after the places that are known.
        position = 0
        for candidate, cost in enumerate(costs):
            if cost == cheapest:
                position = candidate
        order.insert(position, place)

    # Then swap neighbours whenever the votes say they're the wrong way
    # round. Each swap breaks strictly fewer votes, so this always stops.
    swapped = True
    while swapped:
        swapped = False
        for i in range(len(order) - 1):
            first, second = order[i], order[i + 1]
            if _preference(second, first, votes, guess) > _preference(first, second, votes, guess):
                order[i], order[i + 1] = second, first
                swapped = True
    return order


def learn_route(trips, starting_order=(), fade=RECENCY_FADE):
    """The order to walk a store's places in, learned from past trips.

    trips: lists of places in check-off order, oldest trip first.
    starting_order: places in the order to assume before anything is
        learned (numbered aisles, then category order).
    Returns every place from both, best walking order first.
    """
    votes = count_votes(trips, fade)
    guess = guess_votes(list(starting_order))

    places = list(starting_order)
    known = set(places)
    for trip in trips:
        for place in trip:
            if place not in known:
                known.add(place)
                places.append(place)
    return best_order(places, votes, guess)
