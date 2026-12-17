"""Unit tests for route_order.py (adaptive shopping route). No database."""

from route_order import (
    best_order,
    broken_votes,
    count_votes,
    first_visits,
    learn_route,
)


def test_first_visits_keeps_only_the_first_time_at_each_place():
    assert first_visits(["Produce", "Dairy", "Produce", "Bakery", "Dairy"]) == ["Produce", "Dairy", "Bakery"]
    assert first_visits([]) == []


def test_votes_count_every_pair_in_trip_order():
    votes = count_votes([["A", "B", "C"]], fade=1.0)
    assert votes == {("A", "B"): 1.0, ("A", "C"): 1.0, ("B", "C"): 1.0}


def test_newer_trips_count_more():
    votes = count_votes([["B", "A"], ["A", "B"]], fade=0.5)
    assert votes[("A", "B")] == 1.0   # newest trip
    assert votes[("B", "A")] == 0.5   # the one before


def test_no_trips_keeps_the_starting_order():
    assert learn_route([], starting_order=["Aisle 1", "Aisle 2", "Front"]) == ["Aisle 1", "Aisle 2", "Front"]


def test_no_trips_and_nothing_known_is_empty():
    assert learn_route([]) == []


def test_one_trip_overrides_the_starting_guess():
    # The guess says Front comes after the aisles; I walked it first.
    route = learn_route([["Front", "Aisle 1"]], starting_order=["Aisle 1", "Aisle 2", "Front"])
    assert route.index("Front") < route.index("Aisle 1")


def test_majority_of_trips_wins_a_conflict():
    trips = [["A", "B"], ["A", "B"], ["B", "A"]]
    assert learn_route(trips, fade=1.0) == ["A", "B"]


def test_small_trip_cannot_drag_a_section_past_everything():
    """The old running average's problem: a trip that only visited Bakery and
    Dairy pulled Bakery towards the front of the store for good."""
    usual = ["Produce", "Dairy", "Meat", "Bakery", "Checkout"]
    trips = [usual] * 5 + [["Bakery", "Dairy"]] * 3
    route = learn_route(trips)
    # Bakery may move before Dairy (that's what the small trips said)...
    assert route.index("Produce") < route.index("Bakery")
    # ...but it stays after Produce, which the small trips never mentioned.
    assert route[0] == "Produce" and route[-1] == "Checkout"


def test_unseen_place_goes_where_the_starting_guess_says():
    route = learn_route([["A", "C"]], starting_order=["A", "B", "C"])
    assert route == ["A", "B", "C"]


def test_place_seen_only_on_trips_is_added():
    route = learn_route([["Aisle 1", "Deli"]], starting_order=["Aisle 1", "Aisle 2"])
    assert set(route) == {"Aisle 1", "Aisle 2", "Deli"}
    assert route.index("Aisle 1") < route.index("Deli")


def test_store_rearranged_recent_trips_win():
    old_layout = [["A", "B", "C"]] * 6
    new_layout = [["C", "B", "A"]] * 4
    assert learn_route(old_layout + new_layout) == ["C", "B", "A"]


def test_same_input_always_gives_same_order():
    trips = [["A", "B"], ["B", "A"]]  # a perfect tie (with no fading)
    first = learn_route(trips, starting_order=["B", "A"], fade=1.0)
    for _ in range(5):
        assert learn_route(trips, starting_order=["B", "A"], fade=1.0) == first
    # The tie is settled by the starting guess.
    assert first == ["B", "A"]


def test_revisits_do_not_count_twice():
    # Back to Produce at the end for a forgotten lemon.
    route = learn_route([["Produce", "Dairy", "Produce"]] * 3, fade=1.0)
    assert route == ["Produce", "Dairy"]


def test_best_order_breaks_fewest_votes_on_a_cycle():
    # A before B (3 trips), B before C (3), C before A (1): break only the weakest.
    votes = {("A", "B"): 3.0, ("B", "C"): 3.0, ("C", "A"): 1.0}
    order = best_order(["A", "B", "C"], votes)
    assert order == ["A", "B", "C"]
    assert broken_votes(order, votes) == 1.0


def test_tuple_places_work():
    route = learn_route([[("section", "front"), ("aisle", 2)]],
                        starting_order=[("aisle", 1), ("aisle", 2), ("section", "front")])
    assert route.index(("section", "front")) < route.index(("aisle", 2))
