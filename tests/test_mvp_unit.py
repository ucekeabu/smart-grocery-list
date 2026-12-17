"""Independent unit tests for the MVP business logic (route, restock,
receipts, trip actions). Written by a tester who did not write the code.

Everything runs on the temporary database from tests/conftest.py.
"""

from datetime import date, datetime, time, timedelta

import pytest

import receipts
import restock
import route_order
import services
from models import (
    AisleMapping,
    Item,
    NudgeSnooze,
    PurchaseHistory,
    ReceiptAlias,
    ReceiptImport,
    ReceiptLine,
    SectionOrder,
    Trip,
    TripItem,
    db,
    utc_now,
)
from services import GroceryError

TODAY = date(2026, 12, 16)
NOON = datetime.combine(TODAY, time(12))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_item(name, staple=True):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category="Other", is_staple=staple)
    db.session.add(item)
    db.session.commit()
    return item


def buy(item, *days_ago, store_id=None):
    for n in days_ago:
        db.session.add(PurchaseHistory(item_id=item.id, store_id=store_id,
                                       purchased_at=NOON - timedelta(days=n)))
    db.session.commit()


def on_trip(name, staple=False):
    item, _ = services.add_item(name, as_staple=staple, add_to_trip=True)
    return services.find_trip_item(services.get_active_trip(), item)


def suggestion_names(today=TODAY):
    return [row["item"].display_name for row in services.get_restock_suggestions(today=today)]


def shop(store, plan, when):
    """One finished trip at `store`: plan = [(name, aisle_or_section), ...]
    checked off in that order, finished at `when` + a few minutes."""
    services.choose_store_for_trip(store.id)
    rows = []
    for name, place in plan:
        trip_item = on_trip(name)
        if isinstance(place, int):
            services.set_item_location(store.id, trip_item.item_id, aisle_number=place)
        else:
            services.set_item_location(store.id, trip_item.item_id, section_label=place)
        rows.append(trip_item.id)
    for minute, trip_item_id in enumerate(rows):
        services.check_off(trip_item_id, now=when + timedelta(minutes=minute))
    trip = services.get_active_trip()
    services.finish_trip(trip.id, now=when + timedelta(minutes=len(rows) + 1))
    return trip.id


def A(n):
    return ("aisle", n)


def S(label):
    return ("section", label.casefold())


# ---------------------------------------------------------------------------
# route_order.py (pure)
# ---------------------------------------------------------------------------


def test_route_no_trips_no_places_is_empty():
    assert route_order.learn_route([]) == []


def test_route_no_trips_keeps_starting_order():
    assert route_order.learn_route([], [A(1), A(2), S("Deli")]) == [A(1), A(2), S("Deli")]


def test_route_empty_trips_are_harmless():
    assert route_order.learn_route([[], []], [A(1), A(2)]) == [A(1), A(2)]


def test_route_single_place_trip_casts_no_votes():
    assert route_order.count_votes([["x"]]) == {}
    assert route_order.learn_route([["x"]], ["a", "b"]) == ["a", "b", "x"]


def test_route_first_visits_empty_and_repeats():
    assert route_order.first_visits([]) == []
    assert route_order.first_visits(["a", "b", "a", "c", "b"]) == ["a", "b", "c"]


def test_route_conflict_newest_trip_wins():
    assert route_order.learn_route([["a", "b"], ["b", "a"]], ["a", "b"]) == ["b", "a"]


def test_route_exact_tie_is_settled_by_starting_guess():
    trips = [["a", "b"], ["b", "a"]]
    assert route_order.learn_route(trips, ["a", "b"], fade=1.0) == ["a", "b"]
    assert route_order.learn_route(trips, ["b", "a"], fade=1.0) == ["b", "a"]


def test_route_majority_beats_recency_when_strong_enough():
    trips = [["a", "b"]] * 3 + [["b", "a"]]
    assert route_order.learn_route(trips, []) == ["a", "b"]


def test_route_is_deterministic():
    trips = [["c", "a", "b"], ["a", "c"], ["b", "c", "a"], ["a", "b", "c"]]
    results = {tuple(route_order.learn_route(trips, ["a", "b", "c"])) for _ in range(20)}
    assert len(results) == 1


def test_route_incomplete_trip_does_not_move_whole_order():
    full = ["p", "a1", "a2", "a3", "back"]
    trips = [full] * 5 + [["back", "p"]]
    assert route_order.learn_route(trips, full) == full


def test_route_unseen_place_keeps_guess_position():
    assert route_order.learn_route([["a1", "a3"]], ["a1", "a2", "a3"]) == ["a1", "a2", "a3"]


def test_route_places_only_on_trips_are_added_in_trip_order():
    assert route_order.learn_route([["x", "y"]], []) == ["x", "y"]


def test_route_trip_overrides_starting_guess():
    assert route_order.learn_route([["c", "b", "a"]], ["a", "b", "c"]) == ["c", "b", "a"]


def test_route_broken_votes_counts_only_reversed_pairs():
    votes = {("a", "b"): 1.0, ("b", "c"): 2.0}
    assert route_order.broken_votes(["a", "b", "c"], votes) == 0
    assert route_order.broken_votes(["c", "b", "a"], votes) == 3.0


def test_route_count_votes_recency_weights():
    votes = route_order.count_votes([["a", "b"], ["a", "b"]], fade=0.5)
    assert votes == {("a", "b"): 1.5}


def test_route_every_place_returned_once():
    trips = [["a", "b", "a"], ["c"], ["b", "d"]]
    result = route_order.learn_route(trips, ["a", "e"])
    assert sorted(result) == ["a", "b", "c", "d", "e"]


# ---------------------------------------------------------------------------
# walking_route / past_routes_at / group_by_location / sections_used_at
# ---------------------------------------------------------------------------


@pytest.fixture
def store(app):
    return services.add_manual_store("Test Mart")


def test_walking_route_without_history_uses_guess(store):
    for name, aisle, section in [("Rice", 10, None), ("Pasta", 2, None),
                                 ("Lemons", None, "Produce"), ("Gum", None, "Zeta"),
                                 ("Bread", None, "Alpha")]:
        item = make_item(name)
        services.set_item_location(store.id, item.id, aisle, section)
    assert services.walking_route(store) == [A(2), A(10), S("Produce"), S("Alpha"), S("Zeta")]


def test_walking_route_sectionorder_is_starting_guess(store):
    db.session.add(SectionOrder(store_id=store.id, section_label="Back wall", walking_position=0.5))
    db.session.commit()
    item = make_item("Rice")
    services.set_item_location(store.id, item.id, aisle_number=3)
    assert services.walking_route(store) == [S("Back wall"), A(3)]


def test_walking_route_learns_from_trips(store):
    start = utc_now() - timedelta(days=10)
    shop(store, [("Milk", "Back wall"), ("Rice", 1), ("Beans", 5)], start)
    assert services.walking_route(store) == [S("Back wall"), A(1), A(5)]


def test_walking_route_conflicting_trips_newest_wins(store):
    start = utc_now() - timedelta(days=10)
    shop(store, [("Milk", "Back wall"), ("Rice", 1)], start)
    shop(store, [("Rice", 1), ("Milk", "Back wall")], start + timedelta(days=1))
    assert services.walking_route(store) == [A(1), S("Back wall")]


def test_past_routes_ignore_active_trip_and_undone_and_unplaced(store):
    start = utc_now() - timedelta(days=3)
    services.choose_store_for_trip(store.id)
    milk = on_trip("Milk")
    rice = on_trip("Rice")
    eggs = on_trip("Eggs")  # never given a spot
    services.set_item_location(store.id, milk.item_id, section_label="Dairy wall")
    services.set_item_location(store.id, rice.item_id, aisle_number=4)
    services.check_off(rice.id, now=start)
    services.check_off(eggs.id, now=start + timedelta(minutes=1))
    services.check_off(milk.id, now=start + timedelta(minutes=2))
    assert services.past_routes_at(store.id) == []  # still active
    services.undo_check_off(rice.id)
    services.finish_trip(services.get_active_trip().id, carry_over_unchecked=False,
                         now=start + timedelta(minutes=5))
    assert services.past_routes_at(store.id) == [[S("Dairy wall")]]


def test_past_routes_store_switched_mid_trip(app):
    store_a = services.add_manual_store("Store A")
    store_b = services.add_manual_store("Store B")
    services.choose_store_for_trip(store_a.id)
    milk = on_trip("Milk")
    rice = on_trip("Rice")
    services.set_item_location(store_a.id, milk.item_id, aisle_number=7)
    services.check_off(milk.id)
    services.choose_store_for_trip(store_b.id)
    services.set_item_location(store_b.id, rice.item_id, aisle_number=2)
    services.check_off(rice.id)
    services.finish_trip(services.get_active_trip().id)
    assert services.past_routes_at(store_a.id) == [[A(7)]]
    assert services.past_routes_at(store_b.id) == [[A(2)]]
    milk_purchase = PurchaseHistory.query.filter_by(item_id=milk.item_id).one()
    assert milk_purchase.store_id == store_a.id


def test_past_routes_keeps_only_latest_trips(store):
    start = utc_now() - timedelta(days=60)
    for day in range(services.ROUTE_TRIPS_REMEMBERED + 2):
        shop(store, [("Milk", 1)], start + timedelta(days=day))
    assert len(services.past_routes_at(store.id)) == services.ROUTE_TRIPS_REMEMBERED


def test_group_by_location_follows_learned_route(store):
    start = utc_now() - timedelta(days=5)
    shop(store, [("Milk", "Back wall"), ("Rice", 3)], start)
    services.choose_store_for_trip(store.id)
    rice = on_trip("Rice")
    milk = on_trip("Milk")
    new = on_trip("Gadget")  # unplaced, category Other
    groups, locations = services.group_by_location([rice, milk, new], store)
    labels = [label for label, _ in groups]
    assert labels == ["Back wall", "Aisle 3", "Other"]
    assert locations[new.id]["status"] == services.LOCATION_CATEGORY


def test_group_by_location_empty(store):
    assert services.group_by_location([], store) == ([], {})


def test_sections_used_at_in_walking_order_and_spelling(store):
    start = utc_now() - timedelta(days=5)
    shop(store, [("Milk", "Back Wall"), ("Bread", "Bakery corner")], start)
    shop(store, [("Milk", "back wall"), ("Bread", "Bakery corner")], start + timedelta(days=1))
    assert services.sections_used_at(store.id) == ["Back Wall", "Bakery corner"]


def test_sections_used_at_unknown_store_is_empty(store):
    assert services.sections_used_at(store.id) == []


# ---------------------------------------------------------------------------
# restock.py (pure)
# ---------------------------------------------------------------------------


def days_from_gaps(*gaps, start=date(2026, 1, 1)):
    days = [start]
    for gap in gaps:
        days.append(days[-1] + timedelta(days=gap))
    return days


def test_restock_default_method_is_a_real_method():
    assert restock.DEFAULT_METHOD == "recent median"
    assert restock.DEFAULT_METHOD in restock.METHODS


def test_restock_methods_on_hand_example():
    gaps = [7, 7, 7, 21]
    assert restock.mean_gap(gaps) == 10.5
    assert restock.median_gap(gaps) == 7
    assert restock.weighted_gap(gaps) == pytest.approx((7 + 14 + 21 + 84) / 10)
    assert restock.recent_median_gap(gaps) == 7


def test_restock_median_even_count_averages_middle():
    assert restock.median_gap([2, 4, 6, 8]) == 5


def test_restock_weighted_only_last_four():
    assert restock.weighted_gap([100, 5, 5, 5, 5]) == 5


def test_restock_single_gap_all_methods_agree():
    days = days_from_gaps(9)
    for method in restock.METHODS:
        assert restock.usual_gap(days, method) == 9


@pytest.mark.parametrize("days", [[], [date(2026, 1, 1)]])
def test_restock_too_little_history_is_none(days):
    assert restock.usual_gap(days) is None
    assert restock.restock_estimate(days, TODAY) is None


def test_restock_same_day_purchases_are_one_day():
    moments = [datetime(2026, 1, 1, 8), datetime(2026, 1, 1, 20), date(2026, 1, 1)]
    assert restock.distinct_days(moments) == [date(2026, 1, 1)]
    assert restock.usual_gap(restock.distinct_days(moments)) is None


def test_restock_distinct_days_sorts_unsorted_input():
    assert restock.distinct_days([date(2026, 3, 1), datetime(2026, 1, 1, 5)]) == [
        date(2026, 1, 1), date(2026, 3, 1)]


def test_restock_habit_change_followed():
    days = days_from_gaps(14, 14, 14, 14, 14, 14, 7, 7, 7)
    assert restock.usual_gap(days) == 7


def test_restock_one_odd_gap_ignored():
    days = days_from_gaps(7, 7, 30, 7, 7)
    assert restock.usual_gap(days) == 7


def test_restock_due_boundary():
    days = days_from_gaps(7, 7)
    last = days[-1]
    assert restock.restock_estimate(days, last + timedelta(days=7))["is_due"] is True
    assert restock.restock_estimate(days, last + timedelta(days=6))["is_due"] is False


def test_restock_future_purchase_never_due():
    days = days_from_gaps(7)
    estimate = restock.restock_estimate(days, days[-1] - timedelta(days=3))
    assert estimate["days_since_last"] == -3
    assert estimate["is_due"] is False


# ---------------------------------------------------------------------------
# services: restock suggestions, snooze, most_bought, settings
# ---------------------------------------------------------------------------


def test_restock_estimate_service_matches_pure(app):
    days = days_from_gaps(7, 7)
    assert services.restock_estimate(days, TODAY) == restock.restock_estimate(days, TODAY)


def test_suggestion_due_on_exact_day_not_before(app):
    milk = make_item("Milk")
    buy(milk, 21, 14, 7)
    assert suggestion_names() == ["Milk"]
    assert suggestion_names(TODAY - timedelta(days=1)) == []


def test_suggestion_needs_two_days(app):
    milk = make_item("Milk")
    buy(milk, 30)
    assert suggestion_names() == []


def test_suggestion_same_day_purchases_only_one_day(app):
    milk = make_item("Milk")
    buy(milk, 10, 10, 10)
    assert suggestion_names() == []


def test_suggestions_sorted_by_overdue_then_name(app):
    a = make_item("Banana")
    b = make_item("apple")
    c = make_item("Cheese")
    buy(a, 20, 10)   # 10-day rhythm, 10 days ago -> ratio 1.0
    buy(b, 20, 10)   # same ratio: tie broken by name
    buy(c, 14, 7)    # ratio... 7-day, 7 days ago = 1.0 as well
    buy(make_item("Dates"), 9, 6, 3)  # 3-day rhythm, 3 ago -> 1.0
    rows = services.get_restock_suggestions(today=TODAY)
    assert [row["item"].display_name for row in rows] == ["apple", "Banana", "Cheese", "Dates"]


def test_suggestion_more_overdue_first(app):
    buy(make_item("Zucchini"), 28, 21, 14)  # 7-day, 14 ago -> 2.0
    buy(make_item("Apple"), 20, 10)          # 1.0
    assert suggestion_names() == ["Zucchini", "Apple"]


def test_one_off_items_follow_frequency_threshold(app):
    three = make_item("Three", staple=False)
    four = make_item("Four", staple=False)
    buy(three, 21, 14, 7)
    buy(four, 28, 21, 14, 7)
    rows = {row["item"].display_name: row for row in services.most_bought(TODAY)}
    assert rows["Three"]["is_frequent"] is False
    assert rows["Four"]["is_frequent"] is True
    assert suggestion_names() == ["Four"]


def test_frequent_items_beyond_most_bought_top_ten_still_suggested(app):
    names = [f"Thing {letter}" for letter in "ABCDEFGHIJKL"]  # 12 one-off items
    for name in names:
        buy(make_item(name, staple=False), 28, 21, 14, 7)
    assert suggestion_names() == names


def test_suggestions_skip_items_on_trip_bought_or_not(app):
    milk = make_item("Milk")
    eggs = make_item("Eggs")
    buy(milk, 14, 7)
    buy(eggs, 14, 7)
    services.mark_running_low(milk.id)
    trip_item = services.mark_running_low(eggs.id)
    eggs_row = services.find_trip_item(services.get_active_trip(), eggs)
    services.check_off(eggs_row.id)
    assert suggestion_names() == []


def test_snooze_weekly_item_boundaries(app):
    milk = make_item("Milk")
    buy(milk, 21, 14, 7)
    message = services.snooze_suggestion(milk.id, today=TODAY)
    assert "4 days" in message  # round(7 / 2) = round(3.5) = 4
    assert NudgeSnooze.query.one().hidden_until == TODAY + timedelta(days=4)
    for offset in range(4):
        assert suggestion_names(TODAY + timedelta(days=offset)) == []
    assert suggestion_names(TODAY + timedelta(days=4)) == ["Milk"]


def test_snooze_without_history_is_two_days_and_replaces(app):
    milk = make_item("Milk")
    services.snooze_suggestion(milk.id, today=TODAY)
    services.snooze_suggestion(milk.id, today=TODAY + timedelta(days=1))
    snoozes = NudgeSnooze.query.all()
    assert len(snoozes) == 1
    assert snoozes[0].hidden_until == TODAY + timedelta(days=3)


def test_snooze_monthly_item_half_gap(app):
    rice = make_item("Rice")
    buy(rice, 90, 60, 30)
    assert "15 days" in services.snooze_suggestion(rice.id, today=TODAY)


def test_snooze_unknown_item(app):
    with pytest.raises(GroceryError):
        services.snooze_suggestion(999)


def test_most_bought_counts_days_window_and_ties(app):
    a = make_item("b-item", staple=False)
    b = make_item("A-item", staple=False)
    once = make_item("Once", staple=False)
    old = make_item("Old", staple=False)
    buy(a, 5, 5, 4)
    buy(b, 3, 2)
    buy(once, 1, 1, 1)
    buy(old, 121, 130)
    rows = services.most_bought(TODAY)
    assert [(row["item"].display_name, row["days"]) for row in rows] == [("A-item", 2), ("b-item", 2)]


def test_most_bought_window_edge_included(app):
    item = make_item("Edge", staple=False)
    buy(item, services.FREQUENT_WINDOW_DAYS, 1)
    assert [row["days"] for row in services.most_bought(TODAY)] == [2]


def test_most_bought_empty(app):
    assert services.most_bought(TODAY) == []


def test_settings_off_by_default_and_toggle(app):
    assert services.setting_is_on(services.AUTO_ADD_DUE) is False
    services.set_setting(services.AUTO_ADD_DUE, True)
    assert services.setting_is_on(services.AUTO_ADD_DUE) is True
    services.set_setting(services.AUTO_ADD_DUE, False)
    assert services.setting_is_on(services.AUTO_ADD_DUE) is False


def due_milk():
    milk = make_item("Milk")
    now = utc_now()
    for n in (21, 14, 7):
        db.session.add(PurchaseHistory(item_id=milk.id, purchased_at=now - timedelta(days=n)))
    db.session.commit()
    return milk


def test_auto_add_off_by_default(app):
    due_milk()
    on_trip("Bread")
    names = [ti.item.display_name for ti in services.get_active_trip().trip_items]
    assert names == ["Bread"]


def test_auto_add_on_adds_due_items_to_new_trip(app):
    due_milk()
    services.set_setting(services.AUTO_ADD_DUE, True)
    on_trip("Bread")
    names = sorted(ti.item.display_name for ti in services.get_active_trip().trip_items)
    assert names == ["Bread", "Milk"]


def test_auto_add_on_and_adding_the_due_item_itself(app):
    milk = due_milk()
    services.set_setting(services.AUTO_ADD_DUE, True)
    _, message = services.add_item("Milk", as_staple=True, add_to_trip=True)
    assert TripItem.query.filter_by(item_id=milk.id).count() == 1
    # CORRECTED (implementation author, MVP fix round): this originally
    # expected "already on your trip". There was no trip before this tap;
    # the trip it started put Milk on automatically, so from my side Milk
    # was just added. "Already on your trip" contradicts the requirement
    # "provide clear feedback when an item is successfully added" (and the
    # code reviewer flagged that wording as confusing). Still exactly once.
    assert "Added Milk to your trip." in message


# ---------------------------------------------------------------------------
# receipts.py (pure)
# ---------------------------------------------------------------------------


def test_receipt_empty_text():
    assert receipts.product_lines("") == []
    assert receipts.find_date("", TODAY) is None


def test_receipt_skips_totals_payments_refunds():
    text = "MILK 3.99\nSUBTOTAL 3.99\nTAX 0.20\nVISA TEND 4.19\nCOUPON -1.00\nRETURN EGGS -2.99\n"
    assert receipts.product_lines(text) == ["MILK"]


@pytest.mark.parametrize("text, expected", [
    ("12/15/2026", date(2026, 12, 15)),
    ("12-15-26", date(2026, 12, 15)),
    ("2026-12-15", date(2026, 12, 15)),
    ("1/5/26", date(2026, 1, 5)),
    ("13/45/2026", None),            # OCR nonsense
    ("2/29/2026", None),             # not a leap year
    ("12/17/2026", None),            # future
    ("12/14/2025", None),            # > 366 days old
    ("12/15/2025", date(2025, 12, 15)),  # exactly 366 days
    ("no date here", None),
])
def test_receipt_find_date(text, expected):
    assert receipts.find_date(text, TODAY) == expected


def test_receipt_find_date_skips_bad_then_takes_good():
    assert receipts.find_date("13/45/2026 then 12/01/2026", TODAY) == date(2026, 12, 1)


def test_receipt_unicode_and_emoji_lines():
    lines = receipts.product_lines("CRÈME FRAÎCHE 3.99\n🥛 MILK 2.49\n牛乳 1.99\n")
    assert lines[0] == "CRÈME FRAÎCHE"
    assert "MILK" in lines[1]
    assert lines[2] == "牛乳"
    assert receipts.guessed_name("🥛 MILK") == "Milk"


def test_receipt_very_long_line_truncated():
    line = "SUPER " + "LONGWORD " * 40 + "4.99"
    (product,) = receipts.product_lines(line)
    assert len(product) <= receipts.MAX_LINE_LENGTH
    assert len(receipts.alias_key(line)) <= receipts.MAX_LINE_LENGTH


def test_receipt_alias_key_ignores_case_spacing_digits():
    assert receipts.alias_key("GV 2% MLK GAL") == receipts.alias_key("gv   2%  mlk  gal")
    assert receipts.alias_key("GV 2% MLK GAL") == "gv mlk gal"


def test_receipt_match_score_and_guessed_name():
    assert receipts.match_score("GV 2% MLK GAL", "Milk") == 1.0
    assert receipts.match_score("PNT BTR", "Peanut butter") == 1.0
    assert receipts.match_score("BNLS CHKN", "Bread") == 0.0
    assert receipts.match_score("", "Milk") == 0.0
    assert receipts.guessed_name("ORG GRK YOG") == "Organic greek yogurt"
    assert receipts.guessed_name("12 OZ") == ""


class FakeItem:
    def __init__(self, name, staple):
        self.display_name = name
        self.is_staple = staple


def test_receipt_best_match_ties_prefer_staple_then_specific_then_alpha():
    plain = FakeItem("Milk", False)
    staple = FakeItem("milk", True)
    assert receipts.best_match("MLK", [plain, staple]) is staple
    b = FakeItem("Bananas", False)
    a = FakeItem("Apples", False)
    # Neither matches "MILK" -> None
    assert receipts.best_match("MILK", [a, b]) is None
    first = FakeItem("Beta milk", False)
    second = FakeItem("Alpha milk", False)
    # neither fully matches; both 0.5 < threshold
    assert receipts.best_match("MILK", [first, second]) is None


def test_receipt_fingerprint_order_and_spacing_independent():
    one = receipts.receipt_fingerprint(TODAY, None, ["MILK", "EGGS  12CT"])
    two = receipts.receipt_fingerprint(TODAY, None, ["eggs 12ct", "milk"])
    assert one == two
    assert one != receipts.receipt_fingerprint(TODAY, 1, ["MILK", "EGGS 12CT"])
    assert one != receipts.receipt_fingerprint(TODAY - timedelta(days=1), None, ["MILK", "EGGS 12CT"])


# ---------------------------------------------------------------------------
# services: receipts
# ---------------------------------------------------------------------------


def row(raw, name, detail=None, include=True):
    return {"raw": raw, "name": name, "detail": detail, "include": include}


def test_review_receipt_with_no_lines_and_no_date(app):
    review = services.review_receipt("THANK YOU\nnothing here", today=TODAY)
    assert review == {"purchased_on": TODAY, "date_found": False, "rows": []}
    assert services.review_receipt(None, today=TODAY)["rows"] == []


def test_review_receipt_matches_existing_and_guesses_new(app):
    make_item("Milk")
    review = services.review_receipt("12/15/2026\nGV 2% MLK GAL 3.48 N\nORG GRK YOG 4.99\n", today=TODAY)
    assert review["purchased_on"] == date(2026, 12, 15)
    assert review["date_found"] is True
    assert review["rows"] == [
        {"raw": "GV 2% MLK GAL", "name": "Milk", "matched": True},
        {"raw": "ORG GRK YOG", "name": "Organic greek yogurt", "matched": False},
    ]


def test_review_receipt_line_limit(app):
    text = "\n".join(f"PRODUCT{chr(65 + i % 26)} {i}.99" for i in range(200))
    assert len(services.review_receipt(text, today=TODAY)["rows"]) == services.MAX_RECEIPT_LINES


def test_save_receipt_records_generic_name_raw_and_detail(app):
    milk = make_item("Milk")
    message = services.save_receipt([row("GV 2% MLK GAL", "milk", "Great Value 2%")], "2026-12-15",
                                    today=TODAY)
    assert message == "Saved 1 purchase from your receipt."
    line = ReceiptLine.query.one()
    assert line.raw_text == "GV 2% MLK GAL"
    assert line.item_id == milk.id
    assert line.detail == "Great Value 2%"
    purchase = PurchaseHistory.query.one()
    assert purchase.purchased_at == datetime(2026, 12, 15, 12)
    assert Item.query.count() == 1


def test_save_same_receipt_twice_refused(app):
    rows = [row("MLK", "Milk"), row("EGGS", "Eggs")]
    services.save_receipt(rows, "2026-12-15", today=TODAY)
    with pytest.raises(GroceryError, match="already saved"):
        services.save_receipt(list(reversed(rows)), "2026-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 2
    assert ReceiptImport.query.count() == 1


def test_save_receipt_partially_then_fully_no_duplicate_purchases(app):
    services.save_receipt([row("MLK", "Milk"), row("EGGS", "Eggs", include=False)], "2026-12-15",
                          today=TODAY)
    message = services.save_receipt([row("MLK", "Milk"), row("EGGS", "Eggs")], "2026-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 2
    assert "1 was already recorded" in message


def test_save_receipt_after_trip_same_day_not_double_counted(app):
    milk_row = on_trip("Milk")
    services.check_off(milk_row.id, now=datetime(2026, 12, 15, 9))
    message = services.save_receipt([row("GV MLK", "Milk")], "2026-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 1
    assert "0 purchases" in message and "1 was already recorded" in message
    assert ReceiptLine.query.one().purchase_id is None


def test_save_receipt_same_item_twice_on_one_receipt(app):
    message = services.save_receipt([row("MLK", "Milk"), row("MILK 1GAL", "Milk")], "2026-12-15",
                                    today=TODAY)
    assert PurchaseHistory.query.count() == 1
    assert ReceiptLine.query.count() == 2
    assert message == "Saved 1 purchase from your receipt. 1 was already recorded that day."


def test_save_receipt_different_store_same_lines_no_duplicate(app):
    store = services.add_manual_store("Shop")
    services.save_receipt([row("MLK", "Milk")], "2026-12-15", today=TODAY)
    services.save_receipt([row("MLK", "Milk")], "2026-12-15", store_id=store.id, today=TODAY)
    assert PurchaseHistory.query.count() == 1


def test_save_receipt_alias_remembered_and_corrected(app):
    services.save_receipt([row("XYZ SPRD", "Butter")], "2026-12-10", today=TODAY)
    items = Item.query.all()
    assert services.match_receipt_line("xyz  sprd", items).display_name == "Butter"
    services.save_receipt([row("XYZ SPRD", "Margarine")], "2026-12-12", today=TODAY)
    assert ReceiptAlias.query.count() == 1
    assert services.match_receipt_line("XYZ SPRD", Item.query.all()).display_name == "Margarine"
    review = services.review_receipt("XYZ SPRD 2.99", today=TODAY)
    assert review["rows"][0]["name"] == "Margarine"


def test_save_receipt_new_item_is_one_off_then_make_staple(app):
    services.save_receipt([row("ORG GRK YOG", "Greek yogurt")], "2026-12-15", today=TODAY)
    item = Item.query.one()
    assert item.is_staple is False
    assert services.make_staple(item.id) == "Greek yogurt is now in your pantry."
    assert db.session.get(Item, item.id).is_staple is True


def test_save_receipt_unicode_emoji_names(app):
    services.save_receipt([row("🥛 MILK", "Lait 🥛"), row("CRÈME FRAÎCHE", "Crème fraîche")],
                          "2026-12-15", today=TODAY)
    assert sorted(item.display_name for item in Item.query.all()) == ["Crème fraîche", "Lait 🥛"]


def test_save_receipt_very_long_raw_truncated(app):
    services.save_receipt([row("X" * 500, "Thing")], "2026-12-15", today=TODAY)
    assert len(ReceiptLine.query.one().raw_text) <= receipts.MAX_LINE_LENGTH


@pytest.mark.parametrize("raw_date", ["", "garbage", "2026-12-17", "2025-12-14", "2026-02-30", None])
def test_save_receipt_bad_dates(app, raw_date):
    with pytest.raises(GroceryError):
        services.save_receipt([row("MLK", "Milk")], raw_date, today=TODAY)
    assert PurchaseHistory.query.count() == 0


def test_save_receipt_oldest_allowed_date(app):
    services.save_receipt([row("MLK", "Milk")], "2025-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 1


def test_save_receipt_nothing_ticked_or_blank_name(app):
    with pytest.raises(GroceryError):
        services.save_receipt([row("MLK", "Milk", include=False)], "2026-12-15", today=TODAY)
    with pytest.raises(GroceryError):
        services.save_receipt([], "2026-12-15", today=TODAY)
    with pytest.raises(GroceryError):
        services.save_receipt([row("MLK", "   ")], "2026-12-15", today=TODAY)
    assert ReceiptImport.query.count() == 0


def test_receipt_purchases_feed_frequent_and_suggestions(app):
    for day in ("2026-11-18", "2026-11-25", "2026-12-02", "2026-12-09"):
        services.save_receipt([row("OAT MLK", "Oat milk")], day, today=TODAY)
    rows = services.most_bought(TODAY)
    assert rows[0]["item"].display_name == "Oat milk" and rows[0]["is_frequent"]
    assert suggestion_names() == ["Oat milk"]


def test_make_staple_unknown_item(app):
    with pytest.raises(GroceryError):
        services.make_staple(12345)


# ---------------------------------------------------------------------------
# services: trip actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("page, staple, also, expected", [
    ("trip", True, False, True),
    ("trip", False, False, True),
    ("pantry", False, False, True),
    ("pantry", True, False, False),
    ("pantry", True, True, True),
])
def test_should_add_to_trip(page, staple, also, expected):
    assert services.should_add_to_trip(page, staple, also) is expected


def test_add_item_never_duplicates_and_promotes(app):
    services.add_item("Oat Milk", as_staple=False, add_to_trip=True)
    _, message = services.add_item("  oat   MILK ", as_staple=True, add_to_trip=True)
    assert Item.query.count() == 1
    assert Item.query.one().is_staple is True
    assert "now a staple" in message and "already on your trip" in message


def test_check_off_twice_one_purchase_with_store(app):
    store = services.add_manual_store("Shop")
    services.choose_store_for_trip(store.id)
    milk = on_trip("Milk")
    services.check_off(milk.id)
    services.check_off(milk.id)
    purchase = PurchaseHistory.query.one()
    assert purchase.store_id == store.id


def test_undo_check_off_removes_purchase(app):
    milk = on_trip("Milk")
    services.check_off(milk.id)
    services.undo_check_off(milk.id)
    services.undo_check_off(milk.id)
    assert PurchaseHistory.query.count() == 0
    assert db.session.get(TripItem, milk.id).is_checked is False


def test_check_off_on_finished_trip_refused(app):
    milk = on_trip("Milk")
    services.finish_trip(milk.trip_id, carry_over_unchecked=False)
    with pytest.raises(GroceryError):
        services.check_off(milk.id)
    with pytest.raises(GroceryError):
        services.check_off(999999)


def test_remove_from_trip_and_put_back(app):
    milk = on_trip("Milk")
    item_id = milk.item_id
    assert services.remove_from_trip(milk.id) == "Milk"
    assert TripItem.query.count() == 0
    assert "Added Milk" in services.put_back_on_trip(item_id)
    assert "already on your trip" in services.put_back_on_trip(item_id)


def test_removed_trip_item_id_is_not_reused_after_undo(app):
    """A stale screen still holding the removed row's id must not be able to
    act on the row "Undo" created (no double actions from stale taps)."""
    milk = on_trip("Milk")
    old_id, item_id = milk.id, milk.item_id
    services.remove_from_trip(old_id)
    services.put_back_on_trip(item_id)
    new_row = services.find_trip_item(services.get_active_trip(), db.session.get(Item, item_id))
    assert new_row.id != old_id


def test_remove_checked_item_refused(app):
    milk = on_trip("Milk")
    services.check_off(milk.id)
    with pytest.raises(GroceryError, match="Undo"):
        services.remove_from_trip(milk.id)
    assert PurchaseHistory.query.count() == 1


def test_finish_trip_carry_over_and_double_finish(app):
    milk = on_trip("Milk")
    on_trip("Eggs")
    services.check_off(milk.id)
    trip_id = milk.trip_id
    message = services.finish_trip(trip_id)
    assert message == "Trip finished. You bought 1 item. 1 carried to your next trip."
    assert services.finish_trip(trip_id) == "That trip is already finished."
    new = services.get_active_trip()
    assert [ti.item.display_name for ti in new.trip_items] == ["Eggs"]
    with pytest.raises(GroceryError):
        services.finish_trip(424242)


def test_finish_trip_without_carry(app):
    on_trip("Eggs")
    trip_id = services.get_active_trip().id
    assert services.finish_trip(trip_id, carry_over_unchecked=False) == "Trip finished. You bought 0 items."
    assert services.get_active_trip() is None


def finished_trip_with_carry(now):
    milk = on_trip("Milk")
    on_trip("Eggs")
    services.check_off(milk.id, now=now)
    services.finish_trip(milk.trip_id, now=now)
    return milk.trip_id


def test_reopen_within_window_restores_carried_and_new(app):
    now = utc_now()
    old_id = finished_trip_with_carry(now)
    on_trip("Bread")  # added since
    assert services.reopen_trip(old_id, now=now + timedelta(minutes=15)) == "Trip reopened."
    trip = services.get_active_trip()
    assert trip.id == old_id
    names = sorted(ti.item.display_name for ti in trip.trip_items)
    assert names == ["Bread", "Eggs", "Milk"]
    assert Trip.query.count() == 1
    assert PurchaseHistory.query.count() == 1


def test_reopen_after_window_refused(app):
    now = utc_now()
    old_id = finished_trip_with_carry(now)
    with pytest.raises(GroceryError, match="a while ago"):
        services.reopen_trip(old_id, now=now + timedelta(minutes=15, seconds=1))


def test_reopen_refused_after_new_check_off(app):
    now = utc_now()
    old_id = finished_trip_with_carry(now)
    eggs = TripItem.query.filter_by(trip_id=services.get_active_trip().id).one()
    services.check_off(eggs.id)
    with pytest.raises(GroceryError, match="already checked"):
        services.reopen_trip(old_id, now=now + timedelta(minutes=1))


def test_reopen_when_no_new_trip(app):
    now = utc_now()
    milk = on_trip("Milk")
    services.check_off(milk.id, now=now)
    services.finish_trip(milk.trip_id, now=now)
    assert services.get_active_trip() is None
    services.reopen_trip(milk.trip_id, now=now + timedelta(minutes=1))
    assert services.get_active_trip().id == milk.trip_id
    with pytest.raises(GroceryError):
        services.reopen_trip(milk.trip_id, now=now + timedelta(minutes=2))


def test_reopen_keeps_item_re_added_after_buying_it(app):
    """Bought Milk, finished, then added Milk again (need more). Reopening
    must not silently drop that new need.

    CORRECTED (implementation author, MVP fix round): this originally
    expected the reopened trip to show Milk as still to buy. One trip can't
    hold Milk both as bought and as to buy (the spec's "prevent duplicate
    entries" rule, enforced by the database), and un-buying it would lose a
    real purchase. So reopening is refused instead, and the new need is kept
    on the new trip: the bug this test found (the need silently deleted)
    stays covered."""
    now = utc_now()
    milk = on_trip("Milk")
    services.check_off(milk.id, now=now)
    services.finish_trip(milk.trip_id, now=now)
    on_trip("Milk")  # need milk again
    with pytest.raises(GroceryError, match="added Milk again"):
        services.reopen_trip(milk.trip_id, now=now + timedelta(minutes=2))
    trip = services.get_active_trip()
    unchecked = [ti.item.display_name for ti in trip.trip_items if not ti.is_checked]
    assert unchecked == ["Milk"]
    assert PurchaseHistory.query.count() == 1


def test_reopen_unknown_or_active_trip(app):
    with pytest.raises(GroceryError):
        services.reopen_trip(777)
    milk = on_trip("Milk")
    with pytest.raises(GroceryError):
        services.reopen_trip(milk.trip_id)


def test_restore_staple(app):
    item, _ = services.add_item("Milk", as_staple=True, add_to_trip=False)
    services.remove_staple(item.id)
    assert services.restore_staple(item.id) == "Milk is back in your pantry."
    assert db.session.get(Item, item.id).is_staple is True


def test_mark_running_low_twice(app):
    item, _ = services.add_item("Milk", as_staple=True, add_to_trip=False)
    assert services.mark_running_low(item.id) == "Added Milk to your trip."
    assert services.mark_running_low(item.id) == "Milk is already on your trip."
    with pytest.raises(GroceryError):
        services.mark_running_low(31337)


def age_trip(trip, hours):
    then = utc_now() - timedelta(hours=hours)
    trip.started_at = then
    for trip_item in trip.trip_items:
        trip_item.added_at = then
        if trip_item.checked_at is not None:
            trip_item.checked_at = then
    for purchase in PurchaseHistory.query.all():
        purchase.purchased_at = then
    db.session.commit()


def test_stale_boundary_exact(app):
    milk = on_trip("Milk")
    trip = services.get_active_trip()
    edge = services.last_activity(trip) + services.STALE_TRIP_AFTER
    assert services.trip_is_stale(trip, now=edge) is False
    assert services.trip_is_stale(trip, now=edge + timedelta(seconds=1)) is True


def test_add_item_after_stale_bought_trip_starts_new_trip(app):
    milk = on_trip("Milk", staple=True)
    services.check_off(milk.id)
    old_trip = services.get_active_trip()
    age_trip(old_trip, 13)
    _, message = services.add_item("Milk", as_staple=True, add_to_trip=True)
    assert message.startswith("Finished your trip from")
    assert "Added Milk to your trip." in message
    new_trip = services.get_active_trip()
    assert new_trip.id != old_trip.id
    assert [(ti.item.display_name, ti.is_checked) for ti in new_trip.trip_items] == [("Milk", False)]
    assert PurchaseHistory.query.count() == 1


def test_add_item_on_recent_bought_trip_not_finished(app):
    milk = on_trip("Milk")
    services.check_off(milk.id)
    age_trip(services.get_active_trip(), 11)
    _, message = services.add_item("Milk", as_staple=False, add_to_trip=True)
    assert message == "You already bought Milk on this trip."


def test_mark_running_low_after_stale_trip_carries_unchecked(app):
    milk = on_trip("Milk", staple=True)
    on_trip("Eggs")
    services.check_off(milk.id)
    age_trip(services.get_active_trip(), 24)
    message = services.mark_running_low(milk.item_id)
    assert "Finished your trip" in message and "Added Milk" in message
    names = sorted(ti.item.display_name for ti in services.get_active_trip().trip_items)
    assert names == ["Eggs", "Milk"]


def test_stale_trip_bought_item_reappears_in_suggestions(app):
    milk = make_item("Milk")
    buy(milk, 20, 10)
    services.mark_running_low(milk.id)
    row = services.find_trip_item(services.get_active_trip(), milk)
    services.check_off(row.id, now=NOON - timedelta(days=10))
    trip = services.get_active_trip()
    trip.started_at = NOON - timedelta(days=10)
    row = db.session.get(TripItem, row.id)
    row.added_at = NOON - timedelta(days=10)
    db.session.commit()
    # Bought 10 days ago on a trip left open: should be due again (10-day rhythm).
    assert "Milk" in suggestion_names()
