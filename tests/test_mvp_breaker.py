"""Independent "breaker" tests for the MVP round (receipts, Undo, Not yet,
auto-add, two phones, adaptive route ordering).

Tests that pass document protections that hold. Tests that FAIL are
reproducible bugs found by the breaker (see the docstring of each).

Second-phone simulation: `other_phone` runs raw SQL through its own sqlite3
connection (and commits) just before the app's FIRST write of the action
under test, like tests/test_swarm_fixes.py.
"""

import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
import requests
from sqlalchemy import event

import receipts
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
    Store,
    Trip,
    TripItem,
    db,
    utc_now,
)

HX = {"HX-Request": "true"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def other_phone(app):
    """arm(sql_function): run sql_function(conn) right before the app's first write."""
    state = {"fn": None, "fired": False}

    def before_write(conn, cursor, statement, parameters, context, executemany):
        if state["fn"] is None or state["fired"]:
            return
        if not statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            return
        state["fired"] = True
        other = sqlite3.connect(db.engine.url.database, timeout=5)
        try:
            state["fn"](other)
            other.commit()
        finally:
            other.close()

    event.listen(db.engine, "before_cursor_execute", before_write)

    def arm(sql_function):
        state["fn"] = sql_function

    yield arm
    event.remove(db.engine, "before_cursor_execute", before_write)


def make_trip(*names):
    for name in names:
        services.add_item(name, as_staple=True, add_to_trip=True)
    trip = services.get_active_trip()
    return trip, {ti.item.display_name: ti.id for ti in trip.trip_items}


def counts():
    db.session.expire_all()
    return {
        "active_trips": Trip.query.filter_by(status="active").count(),
        "purchases": PurchaseHistory.query.count(),
        "receipts": ReceiptImport.query.count(),
        "items": Item.query.count(),
    }


def no_traceback(response):
    body = response.get_data(as_text=True)
    assert response.status_code < 500, body[:500]
    assert "Traceback" not in body and "sqlalchemy" not in body.lower()
    return body


def receipt_form(rows, purchased_on, store_id=""):
    form = {"purchased_on": purchased_on, "store_id": store_id}
    for index, (raw, name, include) in enumerate(rows):
        form[f"raw_{index}"] = raw
        form[f"name_{index}"] = name
        form[f"detail_{index}"] = ""
        if include:
            form[f"include_{index}"] = "1"
    return form


def today():
    return utc_now().date()


# ---------------------------------------------------------------------------
# Receipts: hostile input
# ---------------------------------------------------------------------------


def test_review_escapes_script_in_receipt_text(client):
    text = '<script>alert(1)</script> MILK 3.99\n"><img src=x onerror=alert(2)> EGGS 2.49\n'
    response = client.post("/receipts/review", data={"receipt_text": text})
    body = no_traceback(response)
    assert "<script>alert(1)</script>" not in body
    assert "<img src=x onerror" not in body


def test_saved_script_name_is_escaped_everywhere(client, app):
    evil = '<script>alert("x")</script>'
    form = receipt_form([("EVIL 1.00", evil, True)], today().isoformat())
    no_traceback(client.post("/receipts/save", data=form))
    services.make_staple(Item.query.one().id)
    for page in ("/pantry", "/receipts", "/trip"):
        body = no_traceback(client.get(page))
        assert evil not in body
    # A second review must not inject the remembered alias unescaped either.
    body = no_traceback(client.post("/receipts/review", data={"receipt_text": "EVIL 1.00"}))
    assert evil not in body


def test_review_huge_unicode_text_never_500s(client):
    lines = []
    lines.append("🥛" * 400 + " 3.99")                       # emoji-only long line
    lines.append("‮KLIM‬ 2.99")                     # RTL override
    lines.append("M​I​L​K 1.99")               # zero-width spaces
    lines.append("حليب طازج 4.50")                            # Arabic
    lines.append("A" * 500 + " 1.00")                         # 500-char line
    lines.extend(f"ITEM{n} WORD{n} {n % 100}.99" for n in range(3000))  # far over 80 lines / 20k chars
    text = "\n".join(lines)
    assert len(text) > 20_000
    response = client.post("/receipts/review", data={"receipt_text": text})
    body = no_traceback(response)
    assert body.count('name="raw_') <= services.MAX_RECEIPT_LINES


def test_review_pathological_whitespace_line_is_fast(client):
    """BUG (ReDoS): receipts.PRICE_AT_END = r"(-?\\$?\\d{1,4}[.,]\\d{2})\\s*[A-Z*]{0,2}\\s*$"
    backtracks quadratically over a long run of whitespace after a price-like
    number. One ~20 KB pasted line keeps a worker busy for seconds."""
    text = "1.11" + " " * 19_900 + "x 1.99"
    start = time.perf_counter()
    response = client.post("/receipts/review", data={"receipt_text": text})
    elapsed = time.perf_counter() - start
    no_traceback(response)
    assert elapsed < 1.0, f"/receipts/review took {elapsed:.2f}s for one 20 KB line"


def test_save_with_missing_and_extra_fields_never_500s(client):
    day = today().isoformat()
    cases = [
        {"purchased_on": day, "raw_0": "MILK", "include_0": "1"},                     # no name_0
        {"purchased_on": day, "name_0": "Milk", "include_0": "1"},                    # no raw_0
        {"purchased_on": day, "raw_0": "MILK", "name_0": "", "include_0": "1"},       # blank name
        {"purchased_on": day, "raw_0": "MILK", "name_0": "M" * 101, "include_0": "1"},  # too long
        {"purchased_on": day, "raw_0": "", "name_0": "Milk", "include_0": "yes"},     # odd include
        {"purchased_on": day, "raw_1": "X", "name_1": "X", "include_1": "1"},         # starts at 1
        {"purchased_on": day, "raw_80": "X", "name_80": "X", "include_80": "1"},      # beyond limit
        {},
    ]
    for form in cases:
        response = client.post("/receipts/save", data=form)
        no_traceback(response)
    # None of the cases above names a valid included row 0 except none; nothing saved.
    assert counts()["purchases"] == 0


def test_save_more_than_80_rows_only_saves_first_80(client):
    rows = [(f"THING{n}", f"Thing {n}", True) for n in range(90)]
    response = client.post("/receipts/save", data=receipt_form(rows, today().isoformat()))
    no_traceback(response)
    assert counts()["purchases"] == services.MAX_RECEIPT_LINES


def test_save_with_gap_in_numbering_does_not_crash(client):
    form = receipt_form([("MILK", "Milk", True)], today().isoformat())
    form.update({"raw_2": "EGGS", "name_2": "Eggs", "include_2": "1"})
    no_traceback(client.post("/receipts/save", data=form))
    assert counts()["purchases"] >= 1


@pytest.mark.parametrize("store_id", ["999999", "-1", "0", "abc", "9" * 40, "1.5", ""])
def test_forged_store_id_is_ignored(client, store_id):
    form = receipt_form([("MILK", "Milk", True)], today().isoformat(), store_id=store_id)
    no_traceback(client.post("/receipts/save", data=form))
    db.session.expire_all()
    receipt = ReceiptImport.query.one()
    assert receipt.store_id is None
    assert PurchaseHistory.query.one().store_id is None


@pytest.mark.parametrize("raw_date", [
    "0000-00-00", "2026-02-29", "2024-02-29", "9999-12-31", "0001-01-01", "", "   ",
    "12/16/2026", "2026-13-01", "x" * 5000, "2026-12-17T00:00", "١٢",
])
def test_bad_receipt_dates_are_refused_without_500(client, raw_date):
    form = receipt_form([("MILK", "Milk", True)], raw_date)
    body = no_traceback(client.post("/receipts/save", data=form))
    if counts()["purchases"]:
        # Only a real date within the last year may have been accepted.
        db.session.expire_all()
        purchased = PurchaseHistory.query.one().purchased_at.date()
        assert purchased <= today() and (today() - purchased).days <= 366
    else:
        assert "date" in body.lower() or "year" in body.lower() or "future" in body.lower()


def test_leap_day_in_range_is_accepted(app):
    # Pick the most recent Feb 29 within a year of a fixed "today".
    fixed_today = datetime(2028, 6, 1).date()
    message = services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True}],
                                    "2028-02-29", today=fixed_today)
    assert "Saved 1 purchase" in message


# ---------------------------------------------------------------------------
# Receipts: duplicates
# ---------------------------------------------------------------------------


def test_same_receipt_twice_is_refused(client):
    form = receipt_form([("GV 2% MLK GAL", "Milk", True), ("BANANAS", "Bananas", True)],
                        today().isoformat())
    no_traceback(client.post("/receipts/save", data=form))
    body = no_traceback(client.post("/receipts/save", data=form))
    assert "already saved" in body
    assert counts()["purchases"] == 2 and counts()["receipts"] == 1


def test_same_receipt_saved_by_other_phone_meanwhile(app, other_phone):
    day = today()
    rows = [{"raw": "MILK", "name": "Milk", "include": True}]
    fingerprint = receipts.receipt_fingerprint(day, None, ["MILK"])
    other_phone(lambda c: c.execute(
        "INSERT INTO receipt_import (store_id, purchased_on, imported_at, fingerprint) "
        "VALUES (NULL, ?, CURRENT_TIMESTAMP, ?)", (day.isoformat(), fingerprint)))
    with pytest.raises(services.GroceryError, match="already saved"):
        services.save_receipt(rows, day.isoformat())
    assert counts()["purchases"] == 0


def test_same_receipt_saved_concurrently_on_live_server(live_server, tmp_path):
    session = requests.Session()
    html = session.get(f"{live_server}/receipts", timeout=10).text
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    form = {"csrf_token": token, "purchased_on": utc_now().date().isoformat(), "store_id": ""}
    for index, (raw, name) in enumerate([("MILK", "Milk"), ("EGGS", "Eggs"), ("KALE", "Kale")]):
        form.update({f"raw_{index}": raw, f"name_{index}": name, f"include_{index}": "1"})
    cookies = session.cookies.get_dict()
    workers = 8
    barrier = threading.Barrier(workers)

    def one(_):
        barrier.wait()
        return requests.post(f"{live_server}/receipts/save", data=form, cookies=cookies, timeout=30)

    with ThreadPoolExecutor(workers) as pool:
        responses = list(pool.map(one, range(workers)))
    assert all(r.status_code < 500 for r in responses), [r.status_code for r in responses]
    conn = sqlite3.connect(tmp_path / "test.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM receipt_import").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM purchase_history").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 3
    finally:
        conn.close()


def test_receipt_after_trip_check_off_same_day_is_not_double_counted(app):
    trip, ids = make_trip("Milk")
    services.check_off(ids["Milk"])
    message = services.save_receipt([{"raw": "GV MLK", "name": "milk", "include": True}],
                                    today().isoformat())
    assert "already recorded" in message
    assert counts()["purchases"] == 1


def test_receipt_for_evening_trip_is_not_double_counted(app):
    """BUG: purchases are stored in UTC, but a receipt's date is the LOCAL
    date printed on it. A trip checked off at 8 pm in New York (01:00 UTC the
    next day) and its receipt (dated that evening) are compared on different
    days by services._already_bought_that_day, so the same shopping is
    recorded twice."""
    receipt_day = today() - timedelta(days=3)
    evening_in_new_york_as_utc = datetime.combine(receipt_day + timedelta(days=1), datetime.min.time()) \
        + timedelta(hours=1)
    trip, ids = make_trip("Milk")
    services.check_off(ids["Milk"], now=evening_in_new_york_as_utc)
    services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True}], receipt_day.isoformat())
    assert counts()["purchases"] == 1, "the same purchase was recorded by the trip AND the receipt"


def test_receipt_line_keeps_purchase_when_trip_check_off_is_undone(app):
    """BUG: a receipt line that matched a trip check-off saves no purchase of
    its own (purchase_id=None). Undoing that check-off afterwards deletes the
    only purchase record, although the confirmed receipt proves the purchase."""
    trip, ids = make_trip("Milk")
    services.check_off(ids["Milk"])
    services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True}], today().isoformat())
    services.undo_check_off(ids["Milk"])
    assert counts()["purchases"] == 1, "confirmed receipt purchase vanished after an undo on the trip"


def test_corrected_wording_after_item_removed_from_pantry(client, app):
    services.add_item("Oat Milk", as_staple=True, add_to_trip=False)
    oat = Item.query.one()
    services.save_receipt([{"raw": "OTLY BRISTA", "name": "Oat Milk", "include": True}],
                          (today() - timedelta(days=2)).isoformat())
    assert ReceiptAlias.query.one().item_id == oat.id
    no_traceback(client.post(f"/items/{oat.id}/remove", headers=HX))
    body = no_traceback(client.post("/receipts/review", data={"receipt_text": "OTLY BRISTA 4.99"}))
    assert 'value="Oat Milk"' in body
    form = receipt_form([("OTLY BRISTA", "Oat Milk", True)], today().isoformat())
    no_traceback(client.post("/receipts/save", data=form))
    db.session.expire_all()
    assert Item.query.count() == 1
    assert db.session.get(Item, oat.id).is_staple is False  # removal respected


def test_zero_width_and_case_variants_do_not_create_duplicate_items(app):
    services.save_receipt([
        {"raw": "MILK", "name": "Milk", "include": True},
        {"raw": "MILK2", "name": "M​ilk", "include": True},
        {"raw": "MILK3", "name": "  MILK  ", "include": True},
    ], today().isoformat())
    assert Item.query.count() == 1
    assert counts()["purchases"] == 1


# ---------------------------------------------------------------------------
# Undo: reopen / put back / restore
# ---------------------------------------------------------------------------


def test_reopen_repeatedly_keeps_one_active_trip(client):
    trip, ids = make_trip("Milk", "Bread")
    client.post(f"/trip-items/{ids['Milk']}/check", headers=HX)
    no_traceback(client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX))
    first = no_traceback(client.post(f"/trips/{trip.id}/reopen", headers=HX))
    assert "Trip reopened" in first
    for _ in range(3):
        body = no_traceback(client.post(f"/trips/{trip.id}/reopen", headers=HX))
        assert "be reopened" in body
    assert counts()["active_trips"] == 1
    db.session.expire_all()
    assert sorted(ti.item.display_name for ti in services.get_active_trip().trip_items) == ["Bread", "Milk"]


@pytest.mark.parametrize("path", [
    "/trips/{active}/reopen", "/trips/0/reopen", "/trips/424242/reopen",
    "/trips/99999999999999999999999999/reopen", "/trips/-1/reopen",
    "/items/424242/put-back", "/items/99999999999999999999999/put-back",
    "/items/424242/restore", "/items/0/restore", "/items/424242/not-yet",
    "/items/424242/make-staple", "/trips/424242/finish",
])
def test_undo_routes_with_bad_ids_never_500(client, path):
    trip, _ = make_trip("Milk")
    url = path.format(active=trip.id)
    for headers in (HX, {}):
        no_traceback(client.post(url, headers=headers))
    assert counts()["active_trips"] == 1


def test_reopen_racing_with_check_off_on_new_trip(app, other_phone):
    """BUG: reopen_trip checks "nothing checked off on the new trip" BEFORE
    its transaction starts. If the other phone checks off a carried item in
    between, reopen still deletes the new trip: the purchase survives with
    trip_item_id=NULL while the reopened trip shows the item as NOT bought,
    so checking it again records a second purchase."""
    trip, ids = make_trip("Milk", "Bread")
    services.check_off(ids["Milk"])
    services.finish_trip(trip.id, carry_over_unchecked=True)
    new_trip = services.get_active_trip()
    bread_on_new = next(ti.id for ti in new_trip.trip_items if ti.item.display_name == "Bread")

    def other_phone_checks_bread(c):
        c.execute("UPDATE trip_item SET is_checked=1, checked_at=CURRENT_TIMESTAMP WHERE id=?",
                  (bread_on_new,))
        c.execute("INSERT INTO purchase_history (item_id, trip_item_id, purchased_at) "
                  "SELECT item_id, id, CURRENT_TIMESTAMP FROM trip_item WHERE id=?", (bread_on_new,))

    other_phone(other_phone_checks_bread)
    try:
        services.reopen_trip(trip.id)
    except services.GroceryError:
        pass  # refusing is a correct answer
    db.session.expire_all()
    bread = Item.query.filter_by(normalized_name="bread").one()
    active = services.get_active_trip()
    bread_row = TripItem.query.filter_by(trip_id=active.id, item_id=bread.id).first()
    assert bread_row is not None and bread_row.is_checked, \
        "Bread was bought on the other phone, but the active trip shows it as still to buy"
    orphans = PurchaseHistory.query.filter_by(item_id=bread.id, trip_item_id=None).count()
    assert orphans == 0


def test_reopen_an_older_trip_after_a_newer_one_was_finished(app):
    """BUG (undo semantics): Undo on an OLDER finish still works after a later
    trip was finished. Bread, carried to trip 2 and bought there, shows up
    again as "to buy" on the reopened trip 1 (a second check-off would
    record a second purchase). Only the latest finish should be undoable."""
    trip1, ids = make_trip("Milk", "Bread")
    services.check_off(ids["Milk"])
    services.finish_trip(trip1.id, carry_over_unchecked=True)
    trip2 = services.get_active_trip()
    services.check_off(trip2.trip_items[0].id)  # Bread bought on trip 2
    services.finish_trip(trip2.id, carry_over_unchecked=True)
    try:
        services.reopen_trip(trip1.id)
    except services.GroceryError:
        return  # refused: fine
    db.session.expire_all()
    active = services.get_active_trip()
    still_to_buy = [ti.item.display_name for ti in active.trip_items if not ti.is_checked]
    assert "Bread" not in still_to_buy, "Bread bought on trip 2 is back on the list after reopening trip 1"


def test_reopen_after_15_minutes_is_refused(app):
    trip, ids = make_trip("Milk")
    services.finish_trip(trip.id, carry_over_unchecked=False)
    later = utc_now() + timedelta(minutes=16)
    with pytest.raises(services.GroceryError, match="a while ago"):
        services.reopen_trip(trip.id, now=later)


def test_finish_then_reopen_then_finish_again_has_no_duplicate_purchases(client):
    trip, ids = make_trip("Milk", "Eggs")
    client.post(f"/trip-items/{ids['Milk']}/check", headers=HX)
    for _ in range(3):
        client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
        client.post(f"/trips/{trip.id}/reopen", headers=HX)
    client.post(f"/trip-items/{ids['Milk']}/check", headers=HX)
    assert counts()["purchases"] == 1
    assert counts()["active_trips"] == 1


def test_put_back_after_trip_finished_goes_on_new_trip(client):
    trip, ids = make_trip("Milk", "Eggs")
    milk_item = Item.query.filter_by(normalized_name="milk").one().id
    no_traceback(client.post(f"/trip-items/{ids['Milk']}/remove", headers=HX))
    no_traceback(client.post(f"/trips/{trip.id}/finish", data={"carry_over": "0"}, headers=HX))
    no_traceback(client.post(f"/items/{milk_item}/put-back", headers=HX))
    no_traceback(client.post(f"/items/{milk_item}/put-back", headers=HX))
    assert counts()["active_trips"] == 1
    db.session.expire_all()
    assert [ti.item_id for ti in services.get_active_trip().trip_items] == [milk_item]


def test_undo_after_stale_trip_auto_finish(client, app):
    trip, ids = make_trip("Milk", "Eggs")
    services.check_off(ids["Milk"])
    old = utc_now() - timedelta(hours=20)
    trip.started_at = old
    for ti in trip.trip_items:
        ti.added_at = old
        if ti.checked_at:
            ti.checked_at = old
    db.session.commit()
    milk = Item.query.filter_by(normalized_name="milk").one()
    body = no_traceback(client.post(f"/items/{milk.id}/running-low", headers=HX))
    assert "Finished your trip" in body
    no_traceback(client.post(f"/trips/{trip.id}/reopen", headers=HX))
    assert counts()["active_trips"] == 1
    assert counts()["purchases"] == 1


# ---------------------------------------------------------------------------
# Not yet / auto-add
# ---------------------------------------------------------------------------


def test_not_yet_for_non_staple_without_history(client):
    item, _ = services.add_item("Saffron", as_staple=False, add_to_trip=False)
    body = no_traceback(client.post(f"/items/{item.id}/not-yet", headers=HX))
    assert "2 days" in body
    body = no_traceback(client.post(f"/items/{item.id}/not-yet", headers=HX))
    assert NudgeSnooze.query.count() == 1


@pytest.mark.parametrize("value", ["1", "0", "yes", "on", "", "1" * 5000, "\x00", "𝟙"])
def test_auto_add_setting_odd_values(client, value):
    no_traceback(client.post("/settings/auto-add", data={"auto_add": value}, headers=HX))
    assert services.setting_is_on(services.AUTO_ADD_DUE) is (value == "1")


def _bought_every_week(name, weeks=4):
    item, _ = services.add_item(name, as_staple=True, add_to_trip=False)
    for week in range(weeks, 0, -1):
        db.session.add(PurchaseHistory(item_id=item.id, purchased_at=utc_now() - timedelta(days=7 * week + 1)))
    db.session.commit()
    return item


def test_auto_add_with_running_low_on_a_due_item(client):
    milk = _bought_every_week("Milk")
    _bought_every_week("Bread")
    services.set_setting(services.AUTO_ADD_DUE, True)
    no_traceback(client.post(f"/items/{milk.id}/running-low", headers=HX))
    db.session.expire_all()
    names = sorted(ti.item.display_name for ti in services.get_active_trip().trip_items)
    assert names == ["Bread", "Milk"]
    assert counts()["active_trips"] == 1


def test_auto_add_does_not_touch_an_existing_trip(client):
    _bought_every_week("Milk")
    services.add_item("Eggs", as_staple=True, add_to_trip=True)
    services.set_setting(services.AUTO_ADD_DUE, True)
    no_traceback(client.post("/items", data={"name": "Jam", "kind": "once"}, headers=HX))
    db.session.expire_all()
    names = sorted(ti.item.display_name for ti in services.get_active_trip().trip_items)
    assert names == ["Eggs", "Jam"]


def test_auto_add_put_back_of_due_item_no_duplicate_row(client):
    milk = _bought_every_week("Milk")
    services.set_setting(services.AUTO_ADD_DUE, True)
    no_traceback(client.post(f"/items/{milk.id}/put-back", headers=HX))
    db.session.expire_all()
    assert TripItem.query.filter_by(item_id=milk.id).count() == 1


# ---------------------------------------------------------------------------
# Two phones
# ---------------------------------------------------------------------------


def test_finish_twice_at_once(app, other_phone):
    trip, ids = make_trip("Milk", "Bread")
    services.check_off(ids["Milk"])

    def other_phone_finishes(c):
        c.execute("UPDATE trip SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=?", (trip.id,))
        c.execute("INSERT INTO trip (status, started_at) VALUES ('active', CURRENT_TIMESTAMP)")
        new_id = c.execute("SELECT id FROM trip WHERE status='active'").fetchone()[0]
        bread = c.execute("SELECT item_id FROM trip_item WHERE id=?", (ids["Bread"],)).fetchone()[0]
        c.execute("INSERT INTO trip_item (trip_id, item_id, is_checked, added_at) "
                  "VALUES (?, ?, 0, CURRENT_TIMESTAMP)", (new_id, bread))

    other_phone(other_phone_finishes)
    message = services.finish_trip(trip.id, carry_over_unchecked=True)
    assert "already finished" in message
    assert counts()["active_trips"] == 1
    assert TripItem.query.count() == 3


def test_reopen_while_other_phone_finishes_new_trip(app, other_phone):
    trip, ids = make_trip("Milk", "Bread")
    services.check_off(ids["Milk"])
    services.finish_trip(trip.id, carry_over_unchecked=True)
    new_trip = services.get_active_trip()
    other_phone(lambda c: c.execute(
        "UPDATE trip SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=?", (new_trip.id,)))
    try:
        services.reopen_trip(trip.id)
    except services.GroceryError:
        pass
    c = counts()
    assert c["active_trips"] <= 1


def test_running_low_on_stale_trip_from_two_phones(app, other_phone):
    trip, ids = make_trip("Milk", "Eggs")
    services.check_off(ids["Milk"])
    old = utc_now() - timedelta(hours=20)
    trip.started_at = old
    for ti in trip.trip_items:
        ti.added_at = old
        if ti.checked_at:
            ti.checked_at = old
    db.session.commit()
    milk = Item.query.filter_by(normalized_name="milk").one()
    eggs = Item.query.filter_by(normalized_name="eggs").one()

    def other_phone_does_running_low_first(c):
        c.execute("UPDATE trip SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=?", (trip.id,))
        c.execute("INSERT INTO trip (status, started_at) VALUES ('active', CURRENT_TIMESTAMP)")
        new_id = c.execute("SELECT id FROM trip WHERE status='active'").fetchone()[0]
        for item_id in (eggs.id, milk.id):
            c.execute("INSERT INTO trip_item (trip_id, item_id, is_checked, added_at) "
                      "VALUES (?, ?, 0, CURRENT_TIMESTAMP)", (new_id, item_id))

    other_phone(other_phone_does_running_low_first)
    message = services.mark_running_low(milk.id)
    assert "Milk" in message
    db.session.expire_all()
    assert counts()["active_trips"] == 1
    active = services.get_active_trip()
    assert sorted(ti.item.display_name for ti in active.trip_items) == ["Eggs", "Milk"]
    assert counts()["purchases"] == 1


# ---------------------------------------------------------------------------
# Route ordering
# ---------------------------------------------------------------------------


def _store_with_sections(count):
    store = Store(name="Huge Mart")
    db.session.add(store)
    db.session.commit()
    trip, _ = make_trip(*[f"Thing {n}" for n in range(count)])
    trip.store_id = store.id
    db.session.commit()
    for item in Item.query.all():
        db.session.add(AisleMapping(store_id=store.id, item_id=item.id,
                                    section_label=f"Section {item.id:04d}"))
    db.session.commit()
    return store, trip


def test_trip_page_with_300_sections_is_fast_enough(client):
    """Route learning (route_order.best_order) is O(n^3) in the number of
    places at a store: every insert tries every position and each try sums
    over the whole order. Hundreds of sections make every Trip refresh slow."""
    _store_with_sections(300)
    start = time.perf_counter()
    response = client.get("/trip")
    elapsed = time.perf_counter() - start
    no_traceback(response)
    assert elapsed < 2.0, f"Trip page took {elapsed:.2f}s with 300 sections"


def test_conflicting_cycles_terminate_and_are_deterministic():
    a, b, c = ("section", "a"), ("section", "b"), ("section", "c")
    trips = [[a, b, c], [b, c, a], [c, a, b]] * 5
    first = route_order.learn_route(trips, [a, b, c])
    for _ in range(5):
        assert route_order.learn_route(trips, [a, b, c]) == first
    assert sorted(first) == sorted([a, b, c])


def test_mapping_changed_after_trips_still_renders(client):
    store = Store(name="Corner Shop")
    db.session.add(store)
    db.session.commit()
    for _ in range(3):
        trip, ids = make_trip("Milk", "Bread")
        trip.store_id = store.id
        db.session.commit()
        for name in ("Milk", "Bread"):
            services.check_off(ids[name])
            item = Item.query.filter_by(normalized_name=name.lower()).one()
            services.set_item_location(store.id, item.id, section_label="Dairy" if name == "Milk" else "Bakery")
        services.finish_trip(trip.id, carry_over_unchecked=False)
    trip, ids = make_trip("Milk", "Bread")
    trip.store_id = store.id
    db.session.commit()
    milk = Item.query.filter_by(normalized_name="milk").one()
    services.set_item_location(store.id, milk.id, aisle_number=7)
    services.clear_item_location(store.id, Item.query.filter_by(normalized_name="bread").one().id)
    body = no_traceback(client.get("/trip"))
    assert "Aisle 7" in body
