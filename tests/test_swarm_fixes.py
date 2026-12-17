"""Regression tests for problems found by the "swarm" testers (after Stage 5).

Each test was written to FAIL before its fix. Many simulate a second phone:
`other_phone` runs some SQL through its own database connection (and
commits) just before the app's FIRST write of the action being tested.
That reproduces "both phones tapped at the same moment" deterministically.
"""

import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import event

import services
from models import PurchaseHistory, Store, Trip, TripItem, db, utc_now

HX = {"HX-Request": "true"}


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


def make_trip(*names, store=None):
    """An active trip with these items (as staples). Returns {name: trip_item_id}."""
    ids = {}
    for name in names:
        item, _ = services.add_item(name, as_staple=True, add_to_trip=True)
    trip = services.get_active_trip()
    if store is not None:
        trip.store_id = store.id
        db.session.commit()
    for trip_item in trip.trip_items:
        ids[trip_item.item.display_name] = trip_item.id
    return trip, ids


def fresh_counts():
    db.session.expire_all()
    return {
        "active_trips": Trip.query.filter_by(status="active").count(),
        "purchases": PurchaseHistory.query.count(),
        "trip_items": TripItem.query.count(),
    }


# ---------------------------------------------------------------------------
# Two phones at once
# ---------------------------------------------------------------------------


def test_check_off_after_other_phone_finished_the_trip(app, other_phone):
    trip, ids = make_trip("Milk")
    other_phone(lambda c: c.execute(
        "UPDATE trip SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=?", (trip.id,)))

    with pytest.raises(services.GroceryError, match="already finished"):
        services.check_off(ids["Milk"])
    assert fresh_counts()["purchases"] == 0


def test_finish_does_not_carry_an_item_checked_off_meanwhile(app, other_phone):
    trip, ids = make_trip("Apples", "Bread", "Cheese")
    apples = ids["Apples"]

    def other_phone_checks_apples(c):
        c.execute("UPDATE trip_item SET is_checked=1, checked_at=CURRENT_TIMESTAMP WHERE id=?", (apples,))
        c.execute("INSERT INTO purchase_history (item_id, trip_item_id, purchased_at) "
                  "SELECT item_id, id, CURRENT_TIMESTAMP FROM trip_item WHERE id=?", (apples,))

    other_phone(other_phone_checks_apples)
    message = services.finish_trip(trip.id, carry_over_unchecked=True)

    assert "bought 1 item" in message and "2 carried" in message
    next_trip = services.get_active_trip()
    carried = sorted(ti.item.display_name for ti in next_trip.trip_items)
    assert carried == ["Bread", "Cheese"]


def test_undo_after_other_phone_finished_keeps_the_purchase(app, other_phone):
    trip, ids = make_trip("Soap")
    services.check_off(ids["Soap"])
    other_phone(lambda c: c.execute(
        "UPDATE trip SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=?", (trip.id,)))

    with pytest.raises(services.GroceryError, match="already finished"):
        services.undo_check_off(ids["Soap"])
    db.session.expire_all()
    assert PurchaseHistory.query.count() == 1
    assert db.session.get(TripItem, ids["Soap"]).is_checked


def test_check_off_after_other_phone_removed_it(app, other_phone):
    trip, ids = make_trip("Rice")
    other_phone(lambda c: c.execute("DELETE FROM trip_item WHERE id=?", (ids["Rice"],)))

    with pytest.raises(services.GroceryError, match="no longer on your trip"):
        services.check_off(ids["Rice"])
    assert fresh_counts()["purchases"] == 0


def test_remove_after_other_phone_checked_it_off(app, other_phone):
    trip, ids = make_trip("Rice")
    rice = ids["Rice"]

    def other_phone_checks_rice(c):
        c.execute("UPDATE trip_item SET is_checked=1, checked_at=CURRENT_TIMESTAMP WHERE id=?", (rice,))
        c.execute("INSERT INTO purchase_history (item_id, trip_item_id, purchased_at) "
                  "SELECT item_id, id, CURRENT_TIMESTAMP FROM trip_item WHERE id=?", (rice,))

    other_phone(other_phone_checks_rice)
    with pytest.raises(services.GroceryError, match="Undo the check-off first"):
        services.remove_from_trip(rice)
    db.session.expire_all()
    purchase = PurchaseHistory.query.one()
    assert purchase.trip_item_id == rice  # still linked, so it can be undone


def test_check_off_records_the_store_chosen_at_that_moment(app, other_phone):
    first = Store(name="First"); second = Store(name="Second")
    db.session.add_all([first, second]); db.session.commit()
    trip, ids = make_trip("Eggs", store=first)
    other_phone(lambda c: c.execute("UPDATE trip SET store_id=? WHERE id=?", (second.id, trip.id)))

    services.check_off(ids["Eggs"])
    db.session.expire_all()
    assert PurchaseHistory.query.one().store_id == second.id


def test_running_low_on_both_phones_is_not_an_error(app, other_phone):
    make_trip("Bread")  # makes the active trip
    milk, _ = services.add_item("Milk", as_staple=True, add_to_trip=False)
    trip = services.get_active_trip()
    other_phone(lambda c: c.execute(
        "INSERT INTO trip_item (trip_id, item_id, is_checked, added_at) VALUES (?, ?, 0, CURRENT_TIMESTAMP)",
        (trip.id, milk.id)))

    message = services.mark_running_low(milk.id)
    assert "already on your trip" in message
    assert TripItem.query.filter_by(item_id=milk.id).count() == 1


# ---------------------------------------------------------------------------
# A trip left open (Finish never tapped)
# ---------------------------------------------------------------------------


def _bought_on_old_open_trip(name, days_ago=2):
    trip, ids = make_trip(name)
    long_ago = utc_now() - timedelta(days=days_ago)
    trip.started_at = long_ago
    services.check_off(ids[name], now=long_ago)
    db.session.get(TripItem, ids[name]).added_at = long_ago
    db.session.commit()
    return trip


def test_running_low_after_forgetting_finish_starts_a_new_trip(app):
    old_trip = _bought_on_old_open_trip("Milk")
    milk = services.find_item_by_name("Milk")

    message = services.mark_running_low(milk.id)

    db.session.expire_all()
    assert db.session.get(Trip, old_trip.id).status == "completed"
    new_trip = services.get_active_trip()
    assert new_trip.id != old_trip.id
    assert [(ti.item.display_name, ti.is_checked) for ti in new_trip.trip_items] == [("Milk", False)]
    assert "Added Milk" in message
    assert PurchaseHistory.query.count() == 1  # the old purchase is kept


def test_pantry_offers_running_low_for_item_bought_on_an_old_open_trip(app, client):
    _bought_on_old_open_trip("Milk")
    rows = {row["item"].display_name: row["trip_status"] for row in services.get_pantry_rows()}
    assert rows["Milk"] is None  # not stuck on "Bought"


def test_recent_open_trip_still_shows_bought(app):
    trip, ids = make_trip("Milk")
    services.check_off(ids["Milk"])
    rows = {row["item"].display_name: row["trip_status"] for row in services.get_pantry_rows()}
    assert rows["Milk"] == "bought"
    message = services.mark_running_low(services.find_item_by_name("Milk").id)
    assert "already bought" in message


# ---------------------------------------------------------------------------
# Stale pages and stores
# ---------------------------------------------------------------------------


def test_old_aisle_picker_does_not_save_at_a_different_store(app, client):
    first = Store(name="First"); second = Store(name="Second")
    db.session.add_all([first, second]); db.session.commit()
    trip, ids = make_trip("Eggs", store=first)
    first_id = first.id
    # The other phone switches store after this phone opened the picker at First.
    trip.store_id = second.id
    db.session.commit()

    response = client.post(f"/trip-items/{ids['Eggs']}/aisle",
                           data={"aisle_number": "4", "store_id": str(first_id)}, headers=HX)
    assert response.status_code == 200
    assert "changed" in response.get_data(as_text=True)
    from models import AisleMapping
    assert AisleMapping.query.count() == 0


def test_favorite_button_sends_the_wanted_state(app, client):
    store = Store(name="Corner Shop")
    db.session.add(store); db.session.commit()
    for _ in range(2):  # an old page tapping "add" twice must not un-star it
        client.post(f"/stores/{store.id}/favorite", data={"favorite": "1"}, headers=HX)
    db.session.expire_all()
    assert db.session.get(Store, store.id).is_favorite is True
    client.post(f"/stores/{store.id}/favorite", data={"favorite": "0"}, headers=HX)
    db.session.expire_all()
    assert db.session.get(Store, store.id).is_favorite is False


def test_manual_search_shows_the_list_instead_of_picking_again(app, client, fake_overpass):
    from conftest import overpass_shop
    fake_overpass([
        overpass_shop("node", 1, "FreshWay", 40.0000, -74.0000),
        overpass_shop("node", 2, "Corner Deli", 40.0060, -74.0000),
    ])
    where = {"latitude": "40.0000", "longitude": "-74.0000", "accuracy": "10"}

    picked = client.post("/stores/nearby", data=where, headers=HX)
    assert picked.headers.get("HX-Redirect")  # Start trip: picks the store I'm in

    listed = client.post("/stores/nearby", data={**where, "auto_pick": "0"}, headers=HX)
    assert listed.headers.get("HX-Redirect") is None  # Change -> Find: let me choose
    assert "Corner Deli" in listed.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Setup and deployment
# ---------------------------------------------------------------------------


def test_production_over_plain_http_says_to_use_https(csrf_app):
    csrf_app.config["IS_PRODUCTION"] = True
    client = csrf_app.test_client()
    response = client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"})
    assert response.status_code == 400
    assert "https://" in response.get_data(as_text=True)

    secure = csrf_app.test_client().post("/items", data={"name": "Milk"}, base_url="https://localhost")
    assert "out of date" in secure.get_data(as_text=True)


def test_sharing_without_password_stops_with_a_sentence_not_a_traceback(tmp_path):
    import os
    import subprocess
    import sys

    project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "HOST": "0.0.0.0", "APP_PASSWORD": "",
           "DATABASE_URL": "sqlite:///" + str(tmp_path / "x.db")}
    result = subprocess.run([sys.executable, "app.py"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "Not starting:" in result.stderr
    assert "Traceback" not in result.stderr
