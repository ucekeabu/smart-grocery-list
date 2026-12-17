"""Edge-case / adversarial tests ("Breaker" suite) for Stage 1.

Failing tests in this file are regression tests for real bugs: they assert
the CORRECT behaviour and are expected to fail until the app is fixed.

Concurrency:
- Threaded tests against the real server (live_server) only assert
  invariants that must hold for every interleaving.
- Races whose outcome depends on timing are reproduced deterministically by
  committing a "concurrent" change from a second SQLite connection at the
  exact moment the app is about to flush (before_flush hook).
"""

import html as htmllib
import re
import sqlite3
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
from sqlalchemy import event
from sqlalchemy.orm import Session

import services
from models import Item, PurchaseHistory, Store, Trip, TripItem, AisleMapping, db

HX = {"HX-Request": "true"}


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def prod_client(app):
    """Client where unhandled exceptions become the real 500 page (as in prod)."""
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    return app.test_client()


def add(client, name, kind="staple", page="pantry"):
    return client.post("/items", data={"name": name, "kind": kind, "page": page}, headers=HX)


def staple(name, category="Other"):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category=category, is_staple=True)
    db.session.add(item)
    db.session.commit()
    return item


def counts():
    db.session.expire_all()
    return {
        "items": Item.query.count(),
        "trips": Trip.query.count(),
        "active": Trip.query.filter_by(status="active").count(),
        "trip_items": TripItem.query.count(),
        "purchases": PurchaseHistory.query.count(),
    }


def db_file():
    return db.engine.url.database


@pytest.fixture
def inject_before_first_flush():
    """Run `fn(sqlite3_conn)` (and commit) just before the app's first write.

    Simulates another request committing in the gap between the app's
    SELECT and its INSERT -- i.e. a real double-tap race, deterministically.

    Corrected after the swarm tests: this used to fire at the app's first
    flush. The trip actions now start with a guarded UPDATE that takes
    the database's write lock before any flush, so a hook at the flush ran
    INSIDE the app's locked transaction and waited on itself ("database is
    locked") -- an interleaving no real second request can produce. It now
    fires just before the first INSERT/UPDATE/DELETE, which is still "between
    the app's SELECT and its INSERT". The assertions are unchanged.
    """
    state = {"fn": None, "fired": False}

    def hook(conn, cursor, statement, parameters, context, executemany):
        if state["fn"] is None or state["fired"]:
            return
        if not statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            return
        state["fired"] = True
        conn = sqlite3.connect(db_file(), timeout=5)
        try:
            state["fn"](conn)
            conn.commit()
        finally:
            conn.close()

    event.listen(db.engine, "before_cursor_execute", hook)

    def arm(fn):
        state["fn"] = fn

    yield arm
    event.remove(db.engine, "before_cursor_execute", hook)


def assert_no_leak(response):
    body = response.get_data(as_text=True)
    for marker in ("Traceback", "File \"", "sqlalchemy", "IntegrityError",
                   "OverflowError", "Werkzeug Debugger"):
        assert marker not in body


# ---------------------------------------------------------------------------
# Name validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["", " ", "   ", "\t", "\n", "\r\n", "\x00", "\t \n\x0b\x0c",
                                  " ", " ", "　", " ", "\x85"])
def test_blank_and_whitespace_names_rejected(client, app, name):
    r = add(client, name)
    assert r.status_code == 200
    assert "Please type an item name." in r.get_data(as_text=True)
    assert counts()["items"] == 0


def test_missing_name_field_rejected(client, app):
    r = client.post("/items", data={"kind": "staple"}, headers=HX)
    assert r.status_code == 200
    assert "Please type an item name." in r.get_data(as_text=True)
    assert counts()["items"] == 0


def test_control_chars_replaced_and_collapsed(client, app):
    add(client, "\tOat\x00\n  Milk\r\x07")
    item = Item.query.one()
    assert item.display_name == "Oat Milk"
    assert all(unicodedata.category(c) != "Cc" for c in item.display_name)


@pytest.mark.parametrize("name", ["​", "‌", "‍", "⁠", "﻿",
                                  "​​ ‍", "­"])
def test_invisible_only_names_rejected(client, app, name):
    """BUG: a name made only of zero-width/format characters looks blank but is saved."""
    r = add(client, name)
    assert "Please type an item name." in r.get_data(as_text=True)
    assert counts()["items"] == 0


@pytest.mark.parametrize("variant", ["Milk​", "​Milk", "Mi​lk", "Milk﻿",
                                     "Mi­lk", "Milk⁠"])
def test_zero_width_variant_is_not_a_duplicate(client, app, variant):
    """BUG: 'Milk' + invisible char creates a second, visually identical item."""
    add(client, "Milk")
    add(client, variant)
    assert Item.query.count() == 1
    assert Item.query.one().display_name == "Milk"


def test_rename_to_zero_width_variant_of_other_item_refused(client, app):
    """BUG: renaming 'Eggs' to 'Milk\\u200b' gives two items that look like 'Milk'."""
    staple("Milk")
    eggs = staple("Eggs")
    r = client.post(f"/items/{eggs.id}/edit", data={"name": "Milk​", "category": "Dairy"},
                    headers=HX)
    assert "You already have an item called Milk" in r.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(Item, eggs.id).display_name == "Eggs"


@pytest.mark.parametrize("variant", ["milk", " MILK ", "mIlK", "\tmilk\n", "ＭＩＬＫ", "Milk  ",
                                     "MILK"])
def test_case_space_fullwidth_variants_are_same_item(client, app, variant):
    add(client, "Milk")
    r = add(client, variant)
    assert Item.query.count() == 1
    assert Item.query.one().display_name == "Milk"  # original display name kept
    assert "already in your pantry" in r.get_data(as_text=True)


def test_composed_vs_decomposed_accent_same_item(client, app):
    add(client, "Café")        # é composed
    add(client, "Café")       # e + combining acute
    add(client, "CAFÉ")
    assert Item.query.count() == 1
    assert Item.query.one().display_name == "Café"


@pytest.mark.parametrize("name", ["חלב", "حليب", "牛奶", "たまご", "김치", "Jalapeño", "Crème fraîche",
                                  "Straße", "🍌", "👨‍🍳 chef salt", "👍🏽 snacks", "🏳️‍🌈 sprinkles",
                                  "Ελληνικό γιαούρτι", "Молоко"])
def test_international_and_emoji_names_round_trip(client, app, name):
    r = add(client, name)
    assert r.status_code == 200
    item = Item.query.one()
    assert item.display_name == name
    page = client.get("/pantry").get_data(as_text=True)
    assert name in page


def test_strasse_vs_strasse_casefold(client, app):
    add(client, "Straße")
    add(client, "STRASSE")
    assert Item.query.count() == 1


@pytest.mark.parametrize("length,ok", [(99, True), (100, True), (101, False), (500, False)])
def test_length_limits(client, app, length, ok):
    r = add(client, "a" * length)
    assert (Item.query.count() == 1) is ok
    if not ok:
        assert "too long" in r.get_data(as_text=True)


def test_length_counted_after_trim_and_collapse(client, app):
    add(client, "   " + "a" * 50 + "      " + "b" * 49 + "   ")  # 100 after cleaning
    assert Item.query.count() == 1
    assert len(Item.query.one().display_name) == 100


def test_length_counted_after_nfc(client, app):
    # 100 decomposed é's = 200 code points typed, 100 after NFC -> accepted.
    add(client, "é" * 100)
    assert Item.query.count() == 1
    assert Item.query.one().display_name == "é" * 100


def test_101_after_nfc_rejected(client, app):
    r = add(client, "é" * 101)
    assert "too long" in r.get_data(as_text=True)
    assert Item.query.count() == 0


def test_nfkc_expanding_name_does_not_crash(client, app):
    # U+FDFA expands to 18 characters under NFKC; the normalized key exceeds
    # 100 chars. SQLite does not enforce VARCHAR length, so it must not crash.
    r = add(client, "ﷺ" * 100)
    assert r.status_code == 200
    assert Item.query.count() == 1


def test_invalid_utf8_in_form_does_not_crash(prod_client, app):
    r = prod_client.post("/items", data=b"name=%ED%A0%80%FF&kind=staple",
                         content_type="application/x-www-form-urlencoded", headers=HX)
    assert r.status_code == 200
    assert_no_leak(r)


# ---------------------------------------------------------------------------
# HTML / JS injection
# ---------------------------------------------------------------------------

PAYLOADS = [
    "<script>alert(1)</script>",
    '" onmouseover="alert(1)',
    "' onfocus='alert(1)' autofocus='",
    "<img src=x onerror=alert(1)>",
    "</textarea><svg onload=alert(1)>",
    "{{7*7}}",
]


@pytest.mark.parametrize("payload", PAYLOADS)
def test_injection_in_name_is_escaped_everywhere(client, app, payload):
    add(client, payload, kind="staple", page="trip")  # pantry + trip
    item = Item.query.one()
    assert item.display_name == payload
    for path in ("/pantry", "/trip"):
        html = client.get(path).get_data(as_text=True)
        assert "<script>alert(1)</script>" not in html
        assert "<img src=x" not in html
        assert "<svg onload" not in html
        assert 'onmouseover="alert(1)' not in html
        assert "onfocus='alert(1)'" not in html
    # flash/message path (HTMX partial) also escaped
    r = add(client, payload)
    body = r.get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body
    assert 'onmouseover="alert(1)' not in body


def test_template_syntax_not_evaluated(client, app):
    add(client, "{{7*7}} {% raw %}")
    html = client.get("/pantry").get_data(as_text=True)
    assert "{{7*7}} {% raw %}" in html


@pytest.mark.parametrize("payload", PAYLOADS)
def test_injection_in_edit_form(client, app, payload):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/edit", data={"name": payload, "category": "Dairy"}, headers=HX)
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == payload
    html = client.get("/pantry").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert 'onmouseover="alert(1)' not in html
    assert "<img src=x" not in html


@pytest.mark.parametrize("category", ["<script>alert(1)</script>", "Dairy ", "dairy", "", None,
                                      "Other\x00", "X" * 1000])
def test_category_tampering_rejected(client, app, category):
    milk = staple("Milk", "Dairy")
    data = {"name": "Milk"}
    if category is not None:
        data["category"] = category
    r = client.post(f"/items/{milk.id}/edit", data=data, headers=HX)
    assert "Please pick a category from the list." in r.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(Item, milk.id).category == "Dairy"


def test_flash_message_escaped_without_htmx(client, app):
    r = client.post("/items", data={"name": "<b>x</b>", "kind": "staple"}, follow_redirects=True)
    html = r.get_data(as_text=True)
    assert "<b>x</b>" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html


# ---------------------------------------------------------------------------
# Renaming / removing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("new_name", ["eggs", "EGGS", " Eggs ", "ＥＧＧＳ"])
def test_rename_to_case_variant_of_other_item_refused(client, app, new_name):
    staple("Eggs")
    milk = staple("Milk")
    r = client.post(f"/items/{milk.id}/edit", data={"name": new_name, "category": "Dairy"},
                    headers=HX)
    assert "You already have an item called Eggs" in r.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == "Milk"
    assert Item.query.count() == 2


def test_rename_to_own_case_variant_allowed(client, app):
    milk = staple("milk")
    client.post(f"/items/{milk.id}/edit", data={"name": "MILK", "category": "Dairy"}, headers=HX)
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == "MILK"


@pytest.mark.parametrize("name", ["", "   ", "　", "a" * 101])
def test_rename_invalid_name_leaves_item_unchanged(client, app, name):
    milk = staple("Milk", "Dairy")
    client.post(f"/items/{milk.id}/edit", data={"name": name, "category": "Produce"}, headers=HX)
    db.session.expire_all()
    item = db.session.get(Item, milk.id)
    assert (item.display_name, item.category) == ("Milk", "Dairy")


def test_rename_missing_name_field(client, app):
    milk = staple("Milk", "Dairy")
    r = client.post(f"/items/{milk.id}/edit", data={"category": "Dairy"}, headers=HX)
    assert r.status_code == 200
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == "Milk"


def test_remove_staple_on_trip_keeps_trip_and_history(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    client.post(f"/items/{milk.id}/remove", headers=HX)
    client.post(f"/items/{milk.id}/remove", headers=HX)  # double-tap
    c = counts()
    assert c["items"] == 1 and c["trip_items"] == 1 and c["purchases"] == 1
    assert "Milk" not in client.get("/pantry").get_data(as_text=True).split("</form>", 1)[-1]
    assert "Milk" in client.get("/trip").get_data(as_text=True)


# ---------------------------------------------------------------------------
# Double taps (sequential)
# ---------------------------------------------------------------------------


def test_repeat_add_same_staple(client, app):
    for _ in range(5):
        add(client, "Milk")
    assert counts()["items"] == 1


def test_repeat_add_from_trip(client, app):
    for _ in range(5):
        add(client, "Milk", page="trip")
    c = counts()
    assert (c["items"], c["trips"], c["trip_items"]) == (1, 1, 1)


def test_repeat_running_low(client, app):
    milk = staple("Milk")
    for _ in range(5):
        r = client.post(f"/items/{milk.id}/running-low", headers=HX)
        assert r.status_code == 200
    c = counts()
    assert (c["trips"], c["trip_items"]) == (1, 1)


def test_repeat_check_off_one_purchase(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    for _ in range(5):
        assert client.post(f"/trip-items/{ti.id}/check", headers=HX).status_code == 200
    assert counts()["purchases"] == 1


def test_repeat_undo_and_recheck(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    for _ in range(3):
        assert client.post(f"/trip-items/{ti.id}/undo", headers=HX).status_code == 200
    assert counts()["purchases"] == 0
    db.session.expire_all()
    assert db.session.get(TripItem, ti.id).is_checked is False
    for _ in range(3):
        client.post(f"/trip-items/{ti.id}/check", headers=HX)
        client.post(f"/trip-items/{ti.id}/undo", headers=HX)
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    assert counts()["purchases"] == 1


def test_running_low_after_checked_off_does_not_duplicate(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    r = client.post(f"/items/{milk.id}/running-low", headers=HX)
    assert "already bought" in r.get_data(as_text=True)
    assert counts()["trip_items"] == 1


def test_repeat_finish_trip(client, app):
    milk = staple("Milk")
    eggs = staple("Eggs")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    client.post(f"/items/{eggs.id}/running-low", headers=HX)
    trip = Trip.query.one()
    ti = TripItem.query.filter_by(item_id=milk.id).one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    for _ in range(4):
        r = client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
        assert r.status_code == 200
    c = counts()
    assert c["trips"] == 2 and c["active"] == 1 and c["purchases"] == 1
    db.session.expire_all()
    assert db.session.get(Trip, trip.id).status == "completed"


def test_remove_from_trip_twice(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    r = client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    assert "no longer on your trip" in r.get_data(as_text=True)


def test_cannot_remove_checked_item(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    r = client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    assert "Undo the check-off first" in r.get_data(as_text=True)
    assert counts()["purchases"] == 1 and counts()["trip_items"] == 1


# ---------------------------------------------------------------------------
# Trip lifecycle
# ---------------------------------------------------------------------------


def test_refresh_pages_mid_trip_changes_nothing(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    before = counts()
    for _ in range(3):
        for path in ("/", "/pantry", "/trip"):
            assert client.get(path).status_code in (200, 302)
    assert counts() == before


def test_get_pages_with_no_data(client, app):
    assert client.get("/trip").status_code == 200
    assert client.get("/pantry").status_code == 200
    assert counts()["trips"] == 0  # viewing must not create a trip


def test_finish_empty_trip(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    trip = Trip.query.one()
    r = client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
    assert r.status_code == 200
    c = counts()
    assert c["purchases"] == 0 and c["active"] == 0 and c["trips"] == 1


@pytest.mark.parametrize("trip_id", [0, 1, 999])
def test_finish_nonexistent_trip(prod_client, app, trip_id):
    r = prod_client.post(f"/trips/{trip_id}/finish", headers=HX)
    assert r.status_code == 200
    assert "doesn't exist" in htmllib.unescape(r.get_data(as_text=True))
    assert counts()["trips"] == 0


def test_finish_without_carry_over_drops_unchecked(client, app):
    milk = staple("Milk")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    trip = Trip.query.one()
    client.post(f"/trips/{trip.id}/finish", headers=HX)  # carry_over absent
    c = counts()
    assert c["active"] == 0 and c["purchases"] == 0


def test_actions_on_items_of_finished_trip_rejected(client, app):
    milk = staple("Milk")
    eggs = staple("Eggs")
    client.post(f"/items/{milk.id}/running-low", headers=HX)
    client.post(f"/items/{eggs.id}/running-low", headers=HX)
    trip = Trip.query.one()
    ti_milk = TripItem.query.filter_by(item_id=milk.id).one()
    ti_eggs = TripItem.query.filter_by(item_id=eggs.id).one()
    client.post(f"/trip-items/{ti_milk.id}/check", headers=HX)
    client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
    before = counts()
    for path in (f"/trip-items/{ti_milk.id}/undo", f"/trip-items/{ti_eggs.id}/check",
                 f"/trip-items/{ti_eggs.id}/remove", f"/trip-items/{ti_milk.id}/remove"):
        r = client.post(path, headers=HX)
        assert r.status_code == 200
        assert "already finished" in r.get_data(as_text=True)
    assert counts() == before
    assert counts()["purchases"] == 1


def test_one_off_leaves_lists_but_keeps_history(client, app):
    add(client, "Birthday candles", kind="once", page="trip")
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/check", headers=HX)
    client.post(f"/trips/{ti.trip_id}/finish", headers=HX)
    assert "Birthday candles" not in client.get("/trip").get_data(as_text=True)
    assert "Birthday candles" not in client.get("/pantry").get_data(as_text=True)
    assert counts()["purchases"] == 1 and counts()["items"] == 1


def test_kind_tampering_does_not_crash(client, app):
    r = client.post("/items", data={"name": "Milk", "kind": "<x>", "page": "<y>"}, headers=HX)
    assert r.status_code == 200
    assert Item.query.count() == 1


# ---------------------------------------------------------------------------
# Invalid ids / methods / error pages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/items/abc/running-low", "/items/-1/running-low",
                                  "/trip-items/1.5/check", "/trips/%00/finish",
                                  "/items//edit", "/trip-items/0x1/undo"])
def test_non_numeric_ids_are_404(prod_client, app, path):
    r = prod_client.post(path, headers=HX)
    assert r.status_code == 404
    assert_no_leak(r)


@pytest.mark.parametrize("path", ["/items/0/running-low", "/items/999/edit", "/items/999/remove",
                                  "/trip-items/999/check", "/trip-items/999/undo",
                                  "/trip-items/999/remove"])
def test_missing_ids_friendly(prod_client, app, path):
    r = prod_client.post(path, data={"name": "x", "category": "Other"}, headers=HX)
    assert r.status_code == 200
    assert "no longer" in r.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/items/99999999999999999999/running-low",
                                  "/items/99999999999999999999/edit",
                                  "/items/99999999999999999999/remove",
                                  "/trip-items/99999999999999999999/check",
                                  "/trip-items/99999999999999999999/undo",
                                  "/trip-items/99999999999999999999/remove",
                                  "/trips/99999999999999999999/finish"])
def test_huge_ids_do_not_500(prod_client, app, path):
    """BUG: ids beyond SQLite's 64-bit range raise OverflowError -> 500."""
    r = prod_client.post(path, data={"name": "x", "category": "Other"}, headers=HX)
    assert r.status_code < 500
    assert_no_leak(r)


@pytest.mark.parametrize("path", ["/items", "/items/1/running-low", "/items/1/edit",
                                  "/items/1/remove", "/trip-items/1/check", "/trip-items/1/undo",
                                  "/trip-items/1/remove", "/trips/1/finish"])
def test_get_on_post_only_routes(prod_client, app, path):
    r = prod_client.get(path)
    assert r.status_code == 405
    assert "That action isn't allowed." in htmllib.unescape(r.get_data(as_text=True))
    assert_no_leak(r)


def test_404_page_friendly(prod_client, app):
    r = prod_client.get("/nope/<script>")
    assert r.status_code == 404
    assert "<script>" not in r.get_data(as_text=True)


def test_unexpected_exception_is_friendly_and_rolls_back(prod_client, app, monkeypatch):
    milk = staple("Milk")

    def boom(item_id):
        item = db.session.get(Item, item_id)
        item.display_name = "HALF WRITTEN"
        db.session.flush()
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(services, "mark_running_low", boom)
    r = prod_client.post(f"/items/{milk.id}/running-low", headers=HX)
    assert r.status_code == 500
    body = r.get_data(as_text=True)
    assert "secret internal detail" not in body and "Something went wrong" in body
    assert_no_leak(r)
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == "Milk"


def test_debug_off_by_default(app):
    assert app.debug is False


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def _csrf_token(client):
    html = client.get("/pantry").get_data(as_text=True)
    return re.search(r'"X-CSRFToken": "([^"]+)"', html).group(1)


@pytest.mark.parametrize("path", ["/items", "/items/1/running-low", "/items/1/edit",
                                  "/items/1/remove", "/trip-items/1/check", "/trip-items/1/undo",
                                  "/trip-items/1/remove", "/trips/1/finish"])
def test_csrf_missing_rejected(csrf_app, path):
    client = csrf_app.test_client()
    client.get("/pantry")
    r = client.post(path, data={"name": "Evil", "kind": "staple", "category": "Other"}, headers=HX)
    assert r.status_code == 400
    assert "reload" in r.get_data(as_text=True)
    assert Item.query.count() == 0


def test_csrf_invalid_and_cross_session_rejected(csrf_app):
    client = csrf_app.test_client()
    token = _csrf_token(client)
    r = client.post("/items", data={"name": "Evil"}, headers={**HX, "X-CSRFToken": "garbage"})
    assert r.status_code == 400
    other = csrf_app.test_client()
    other.get("/pantry")
    r = other.post("/items", data={"name": "Evil"}, headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 400
    assert Item.query.count() == 0
    r = client.post("/items", data={"name": "Good"}, headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 200
    assert Item.query.count() == 1


def test_csrf_form_field_works_without_htmx(csrf_app):
    client = csrf_app.test_client()
    token = _csrf_token(client)
    r = client.post("/items", data={"name": "Good", "csrf_token": token})
    assert r.status_code == 302


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------


def test_seed_is_idempotent(app):
    import seed
    seed.seed()
    first = (Item.query.count(), Store.query.count(), AisleMapping.query.count())
    seed.seed()
    seed.seed()
    assert (Item.query.count(), Store.query.count(), AisleMapping.query.count()) == first
    assert first[0] == 10 and first[1] == 3
    assert Item.query.filter_by(is_staple=True).count() == 10
    chains = {s.chain_key for s in Store.query.all()}
    assert chains == {"freshway", None}


def test_seed_after_user_added_case_variant(client, app):
    import seed
    add(client, "  MILK ")
    seed.seed()
    assert Item.query.filter_by(normalized_name="milk").count() == 1
    assert Item.query.count() == 10


# ---------------------------------------------------------------------------
# Deterministic race reproductions (another request commits in the gap)
# ---------------------------------------------------------------------------


def test_race_add_same_new_item_does_not_500(prod_client, app, inject_before_first_flush):
    """BUG: double-tap 'Add' of a NEW item -> IntegrityError at flush -> 500."""
    inject_before_first_flush(lambda c: c.execute(
        "INSERT INTO item (display_name, normalized_name, category, is_staple, created_at) "
        "VALUES ('Milk', 'milk', 'Other', 1, '2026-01-01 00:00:00')"))
    r = add(prod_client, "Milk")
    assert r.status_code == 200
    assert_no_leak(r)
    assert counts()["items"] == 1


def test_race_running_low_trip_creation_does_not_500(prod_client, app, inject_before_first_flush):
    """BUG: two first-of-trip 'Running low' taps race to create the trip -> 500."""
    milk = staple("Milk")
    eggs = staple("Eggs")
    inject_before_first_flush(lambda c: (
        c.execute("INSERT INTO trip (status, started_at) VALUES ('active', '2026-01-01 00:00:00')"),
        c.execute("INSERT INTO trip_item (trip_id, item_id, is_checked, added_at) "
                  f"VALUES (last_insert_rowid(), {eggs.id}, 0, '2026-01-01 00:00:00')")))
    r = prod_client.post(f"/items/{milk.id}/running-low", headers=HX)
    assert r.status_code == 200
    assert_no_leak(r)
    assert counts()["active"] == 1


def test_race_double_finish_with_carry_over_does_not_500(prod_client, app,
                                                         inject_before_first_flush):
    """BUG: double-tap 'Finish trip' with carry-over -> 2nd request's new trip
    violates only_one_active_trip at flush (not commit) -> 500."""
    milk = staple("Milk")
    prod_client.post(f"/items/{milk.id}/running-low", headers=HX)
    trip = Trip.query.one()

    def other_request_finished(c):
        c.execute("UPDATE trip SET status='completed', completed_at='2026-01-01' WHERE id=?",
                  (trip.id,))
        c.execute("INSERT INTO trip (status, started_at) VALUES ('active', '2026-01-01')")
        c.execute("INSERT INTO trip_item (trip_id, item_id, is_checked, added_at) "
                  f"VALUES (last_insert_rowid(), {milk.id}, 0, '2026-01-01')")

    db.session.expire_all()
    inject_before_first_flush(other_request_finished)
    r = prod_client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
    assert r.status_code == 200
    assert_no_leak(r)
    c = counts()
    assert c["active"] == 1 and c["trips"] == 2 and c["trip_items"] == 2


def test_race_double_check_off_is_safe(prod_client, app, inject_before_first_flush):
    """Survives: the purchase UNIQUE rule turns a racing check-off into a no-op."""
    milk = staple("Milk")
    prod_client.post(f"/items/{milk.id}/running-low", headers=HX)
    ti = TripItem.query.one()
    db.session.expire_all()
    inject_before_first_flush(lambda c: (
        c.execute("UPDATE trip_item SET is_checked=1, checked_at='2026-01-01' WHERE id=?", (ti.id,)),
        c.execute("INSERT INTO purchase_history (item_id, trip_item_id, purchased_at) "
                  f"VALUES ({milk.id}, {ti.id}, '2026-01-01')")))
    r = prod_client.post(f"/trip-items/{ti.id}/check", headers=HX)
    assert r.status_code == 200
    assert counts()["purchases"] == 1


# ---------------------------------------------------------------------------
# Truly concurrent requests against the real threaded server (CSRF on)
# These assert invariants that must hold for EVERY interleaving.
# ---------------------------------------------------------------------------


def _live_session(base):
    s = requests.Session()
    html = s.get(f"{base}/pantry", timeout=10).text
    token = re.search(r'"X-CSRFToken": "([^"]+)"', html).group(1)
    return s.cookies.get_dict(), {"HX-Request": "true", "X-CSRFToken": token}


def _hammer(base, path, data=None, n=12):
    cookies, headers = _live_session(base)
    barrier = threading.Barrier(n)

    def one(_):
        barrier.wait()
        return requests.post(f"{base}{path}", data=data or {}, cookies=cookies,
                             headers=headers, timeout=30)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(one, range(n)))


def _sql(tmp_path, query):
    conn = sqlite3.connect(tmp_path / "test.db")
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def test_concurrent_check_off_single_purchase(live_server, tmp_path):
    cookies, headers = _live_session(live_server)
    requests.post(f"{live_server}/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                  cookies=cookies, headers=headers, timeout=10)
    (ti_id,) = _sql(tmp_path, "SELECT id FROM trip_item")[0]
    responses = _hammer(live_server, f"/trip-items/{ti_id}/check")
    assert [r.status_code for r in responses] == [200] * len(responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM purchase_history")[0][0] == 1


def test_concurrent_undo_leaves_no_purchase(live_server, tmp_path):
    cookies, headers = _live_session(live_server)
    requests.post(f"{live_server}/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                  cookies=cookies, headers=headers, timeout=10)
    (ti_id,) = _sql(tmp_path, "SELECT id FROM trip_item")[0]
    requests.post(f"{live_server}/trip-items/{ti_id}/check", cookies=cookies, headers=headers,
                  timeout=10)
    responses = _hammer(live_server, f"/trip-items/{ti_id}/undo")
    assert all(r.status_code == 200 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM purchase_history")[0][0] == 0
    assert _sql(tmp_path, "SELECT is_checked FROM trip_item")[0][0] == 0


def test_concurrent_running_low_existing_trip_no_duplicates(live_server, tmp_path):
    cookies, headers = _live_session(live_server)
    for name in ("Milk", "Eggs"):
        requests.post(f"{live_server}/items", data={"name": name, "kind": "staple"},
                      cookies=cookies, headers=headers, timeout=10)
    eggs_id = _sql(tmp_path, "SELECT id FROM item WHERE normalized_name='eggs'")[0][0]
    milk_id = _sql(tmp_path, "SELECT id FROM item WHERE normalized_name='milk'")[0][0]
    # Trip already exists, so only the TripItem insert can race (caught at commit).
    requests.post(f"{live_server}/items/{eggs_id}/running-low", cookies=cookies, headers=headers,
                  timeout=10)
    responses = _hammer(live_server, f"/items/{milk_id}/running-low")
    assert all(r.status_code == 200 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip_item")[0][0] == 2
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status='active'")[0][0] == 1


def test_concurrent_add_and_finish_db_invariants(live_server, tmp_path):
    """Whatever the HTTP results, the DB must never hold duplicates."""
    _hammer(live_server, "/items", data={"name": " MILK ", "kind": "once", "page": "trip"})
    assert _sql(tmp_path, "SELECT COUNT(*) FROM item")[0][0] == 1
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status='active'")[0][0] == 1
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip_item")[0][0] == 1
    (trip_id,) = _sql(tmp_path, "SELECT id FROM trip")[0]
    _hammer(live_server, f"/trips/{trip_id}/finish", data={"carry_over": "1"})
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status='active'")[0][0] == 1
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip")[0][0] == 2
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip_item")[0][0] == 2
    assert _sql(tmp_path, "SELECT status FROM trip WHERE id=%d" % trip_id)[0][0] == "completed"


# ===========================================================================
# ===========================================================================
# STAGE 2 BREAKER TESTS
# Autocomplete (GET /items/suggest), suggestion taps, HTMX response headers,
# progress counts, category groups, large lists, Stage 1 invariants.
# Failing tests here are regression tests for real bugs (correct behaviour
# is asserted).
# ===========================================================================
# ===========================================================================

import json  # noqa: E402
from html.parser import HTMLParser  # noqa: E402

from playwright.sync_api import expect  # noqa: E402


class _SuggestionParser(HTMLParser):
    """Collect each suggestion button's hx-vals (as the browser decodes the
    attribute) and its visible text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buttons = []
        self._in_button = False

    def handle_starttag(self, tag, attrs):
        if tag == "button":
            self._in_button = True
            self.buttons.append({"attrs": dict(attrs), "text": ""})

    def handle_endtag(self, tag):
        if tag == "button":
            self._in_button = False

    def handle_data(self, data):
        if self._in_button:
            self.buttons[-1]["text"] += data


def suggest(client, typed, headers=HX):
    r = client.get("/items/suggest", query_string={"name": typed}, headers=headers)
    assert r.status_code == 200
    parser = _SuggestionParser()
    parser.feed(r.get_data(as_text=True))
    return r, parser.buttons


def suggested_names(client, typed):
    """Names the browser would POST when each suggestion is tapped."""
    _, buttons = suggest(client, typed)
    return [json.loads(b["attrs"]["hx-vals"])["name"] for b in buttons]


def tap_suggestion(client, name, page="trip", kind="once", typed="whatever"):
    """What htmx sends for a suggestion tap: the form's fields, with the
    suggested name (hx-vals) replacing what was typed."""
    return client.post("/items", data={"name": name, "kind": kind, "page": page,
                                       "csrf_token": "x"}, headers=HX)


def one_off(name):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category="Other", is_staple=False)
    db.session.add(item)
    db.session.commit()
    return item


def progress_text(body):
    m = re.search(r">\s*(\d+) of (\d+) done\s*<", body)
    return (int(m.group(1)), int(m.group(2))) if m else None


def progress_percent(body):
    m = re.search(r'style="width: (\d+)%"', body)
    return int(m.group(1)) if m else None


def trip_body(client):
    r = client.get("/trip")
    assert r.status_code == 200
    return r.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Stage 2: autocomplete input fuzzing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["", "?name=", "?name=%20%20%20", "?name=%09%0A%0D",
                                   "?name=%E2%80%8B", "?name=%00", "?other=milk",
                                   "?name", "?name=%ED%A0%80", "?name=%FF%FE"])
def test_s2_suggest_empty_blank_missing_or_garbage(prod_client, app, query):
    staple("Milk")
    r = prod_client.get("/items/suggest" + query, headers=HX)
    assert r.status_code == 200
    assert "<button" not in r.get_data(as_text=True)
    assert_no_leak(r)


@pytest.mark.parametrize("typed", ["m" * 10_000, " " * 10_000, "🥛" * 10_000,
                                   "%" * 10_000, "\u200b" * 10_000 + "milk"])
def test_s2_suggest_huge_input_does_not_crash(prod_client, app, typed):
    staple("Milk")
    r = prod_client.get("/items/suggest", query_string={"name": typed}, headers=HX)
    assert r.status_code == 200
    assert_no_leak(r)


def test_s2_suggest_zero_width_padding_is_ignored(client, app):
    staple("Milk")
    assert suggested_names(client, "\u200bmi\u200b") == ["Milk"]


def test_s2_suggest_duplicated_param_uses_one_value(client, app):
    staple("Milk")
    staple("Bread")
    r = client.get("/items/suggest?name=mi&name=br", headers=HX)
    assert r.status_code == 200
    parser = _SuggestionParser()
    parser.feed(r.get_data(as_text=True))
    assert len(parser.buttons) == 1


@pytest.mark.parametrize("typed,expected", [
    ("%", ["100% Juice"]),
    ("_", ["a_b"]),
    ("a_", ["a_b"]),
    ("a%", []),
    ("\\", ["C:\\Food"]),
    ("/", ["50/50 Bar"]),
    ("//", []),
    ("[a]", ["[a] Tag"]),
    ("'", ["It's"]),
    ('"', ['Say "Cheese"']),
])
def test_s2_suggest_like_wildcards_match_literally(client, app, typed, expected):
    for name in ["100% Juice", "a_b", "axb", "C:\\Food", "50/50 Bar", "[a] Tag", "It's",
                 'Say "Cheese"', "Apple"]:
        staple(name)
    assert suggested_names(client, typed) == expected


@pytest.mark.parametrize("name,typed", [
    ("שלום חלב", "של"),          # Hebrew (RTL)
    ("حليب", "حل"),              # Arabic (RTL)
    ("🥛 Milk", "🥛"),
    ("👨‍🍳 Chef Mix", "👨‍🍳"),
    ("Crème fraîche", "CRÈME"),
    ("Crème fraîche", "Cre\u0300me"),  # decomposed accent
    ("Milk", "ＭＩＬ"),          # full-width
    ("Straße Snack", "STRASS"),
    ("日本茶", "本"),
])
def test_s2_suggest_unicode_matching(client, app, name, typed):
    staple(name)
    assert suggested_names(client, typed) == [name]


def test_s2_suggest_rtl_override_in_query_is_stripped(client, app):
    staple("Milk")
    assert suggested_names(client, "\u202emi\u202c") == ["Milk"]


def test_s2_suggest_prefix_first_then_contains_max_six(client, app):
    for name in ["Hummus", "Coconut Milk", "Milk", "Mint", "Mince", "Mixed Nuts",
                 "Millet", "Mild Salsa", "Almond Milk"]:
        one_off(name)
    names = suggested_names(client, "mi")
    assert len(names) == 6
    # Every "starts with" name comes before any "contains" name.
    assert all(n.casefold().startswith("mi") for n in names)
    names = suggested_names(client, "milk")
    assert names[0] == "Milk"
    assert set(names[1:]) == {"Coconut Milk", "Almond Milk"}


def test_s2_suggest_includes_staples_and_past_one_offs(client, app):
    staple("Milk")
    add(client, "Mints", kind="once", page="trip")
    trip_id = Trip.query.one().id
    client.post(f"/trips/{trip_id}/finish", data={}, headers=HX)
    client.post(f"/items/{Item.query.filter_by(display_name='Milk').one().id}/remove",
                headers=HX)  # no longer a staple
    assert sorted(suggested_names(client, "mi")) == ["Milk", "Mints"]


def test_s2_suggest_is_read_only(client, app):
    staple("Milk")
    before = counts()
    for _ in range(5):
        suggest(client, "milk")
    assert counts() == before


# ---------------------------------------------------------------------------
# Stage 2: malicious names in the suggestion list
# ---------------------------------------------------------------------------

SUGGEST_PAYLOADS = [
    "' onmouseover='alert(1)",
    "'}' hx-post='/trips/1/finish",
    '"}, "name": "pwned',
    "</script><script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "&quot; &#39; &amp;",
    "javascript:alert(1)",
    "js:alert(1)",
    "{{7*7}}",
    "\\u0027 \\\" \\\\",
    "x\u2028y\u2029z",
    "a' b \" c < d > e & f",
]


@pytest.mark.parametrize("payload", SUGGEST_PAYLOADS)
def test_s2_suggestion_hx_vals_cannot_be_broken_out_of(client, app, payload):
    add(client, payload)
    item = Item.query.one()
    r, buttons = suggest(client, item.display_name[:2])
    raw = r.get_data(as_text=True)
    assert len(buttons) == 1
    attrs = buttons[0]["attrs"]
    # Only the attributes the template writes: nothing injected.
    assert set(attrs) == {"type", "hx-post", "hx-vals", "hx-disabled-elt", "class"}
    assert attrs["hx-post"] == "/items"
    # hx-vals must be a JSON object that decodes to exactly the stored name,
    # and must start with "{" (so htmx never treats it as a js: expression).
    assert attrs["hx-vals"].startswith("{")
    assert json.loads(attrs["hx-vals"]) == {"name": item.display_name}
    # Visible text is the name, escaped (no live markup).
    assert item.display_name in buttons[0]["text"]
    assert "<script>" not in raw and "<img" not in raw


@pytest.mark.parametrize("payload", SUGGEST_PAYLOADS)
def test_s2_tapping_malicious_suggestion_adds_same_item(client, app, payload):
    add(client, payload)
    name = suggested_names(client, Item.query.one().display_name[:2])[0]
    r = tap_suggestion(client, name)
    assert r.status_code == 200
    assert r.headers.get("HX-Trigger") == "item-added"
    c = counts()
    assert c["items"] == 1 and c["trip_items"] == 1
    body = r.get_data(as_text=True)
    assert "<script>alert" not in body and "<img src=x" not in body


@pytest.mark.parametrize("name", [
    "Milk\u200b\u200d🥛", "a\u200d\u200d😀", "e\u200b\u0301clair", "  Oat \t Milk ",
    "שלום\u200f", "Ｍｉｌｋ", "\u0344x",
])
def test_s2_suggestion_tap_round_trip_never_duplicates(client, app, name):
    """Whatever the stored display name, posting it back finds the same item."""
    add(client, name, kind="once", page="trip")
    stored = Item.query.one()
    typed = services.normalize_name(stored.display_name)[:1]
    names = suggested_names(client, typed)
    assert names == [stored.display_name]
    for _ in range(3):
        assert tap_suggestion(client, names[0]).status_code == 200
    assert counts()["items"] == 1
    assert counts()["trip_items"] == 1


# ---------------------------------------------------------------------------
# Stage 2: tapping stale suggestions
# ---------------------------------------------------------------------------


def test_s2_tap_suggestion_after_item_renamed(prod_client, app):
    milk = staple("Milk")
    name = suggested_names(prod_client, "mi")[0]
    prod_client.post(f"/items/{milk.id}/edit", data={"name": "Whole Milk", "category": "Dairy"},
                     headers=HX)
    r = tap_suggestion(prod_client, name)
    assert r.status_code == 200
    assert_no_leak(r)
    # No two items share a name; the renamed item is untouched.
    db.session.expire_all()
    names = sorted(i.normalized_name for i in Item.query.all())
    assert len(names) == len(set(names))
    assert db.session.get(Item, milk.id).display_name == "Whole Milk"


def test_s2_tap_suggestion_renamed_to_case_variant(client, app):
    milk = staple("milk")
    name = suggested_names(client, "mi")[0]
    client.post(f"/items/{milk.id}/edit", data={"name": "MILK", "category": "Dairy"}, headers=HX)
    tap_suggestion(client, name)
    assert counts()["items"] == 1
    assert counts()["trip_items"] == 1


def test_s2_tap_suggestion_after_staple_removed(client, app):
    milk = staple("Milk")
    name = suggested_names(client, "mi")[0]
    client.post(f"/items/{milk.id}/remove", headers=HX)
    r = tap_suggestion(client, name, page="pantry", kind="staple")
    assert r.status_code == 200 and r.headers.get("HX-Trigger") == "item-added"
    db.session.expire_all()
    assert counts()["items"] == 1
    assert db.session.get(Item, milk.id).is_staple is True


def test_s2_tap_suggestion_after_trip_item_removed_or_trip_finished(client, app):
    add(client, "Milk", kind="once", page="trip")
    name = suggested_names(client, "mi")[0]
    ti = TripItem.query.one()
    client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    assert tap_suggestion(client, name).status_code == 200
    assert counts()["trip_items"] == 1
    trip_id = Trip.query.filter_by(status="active").one().id
    client.post(f"/trips/{trip_id}/finish", data={}, headers=HX)
    assert tap_suggestion(client, name).status_code == 200
    c = counts()
    assert c["items"] == 1 and c["active"] == 1 and c["trip_items"] == 2


def test_s2_tap_suggestion_for_item_deleted_from_db(prod_client, app):
    milk = staple("Milk")
    name = suggested_names(prod_client, "mi")[0]
    db.session.delete(milk)
    db.session.commit()
    r = tap_suggestion(prod_client, name)
    assert r.status_code == 200
    assert_no_leak(r)
    assert counts()["items"] == 1


def test_s2_rapid_repeated_suggestion_taps(client, app):
    staple("Milk")
    name = suggested_names(client, "mi")[0]
    responses = [tap_suggestion(client, name) for _ in range(10)]
    assert all(r.status_code == 200 for r in responses)
    assert "Added Milk to your trip." in responses[0].get_data(as_text=True)
    assert "already on your trip" in responses[-1].get_data(as_text=True)
    c = counts()
    assert c["items"] == 1 and c["trip_items"] == 1 and c["active"] == 1
    # The suggestion now says it is on the trip.
    _, buttons = suggest(client, "mi")
    assert "On trip" in buttons[0]["text"]


def test_s2_suggestion_status_labels(client, app):
    staple("Milk A")
    staple("Milk B")
    one_off("Milk C")
    add(client, "Milk B", page="trip")
    add(client, "Milk D", kind="once", page="trip")
    client.post(f"/trip-items/{TripItem.query.join(Item).filter(Item.display_name == 'Milk D').one().id}/check",
                headers=HX)
    _, buttons = suggest(client, "milk")
    labels = {json.loads(b["attrs"]["hx-vals"])["name"]: " ".join(b["text"].split())
              for b in buttons}
    assert labels["Milk A"].endswith("Staple")
    assert labels["Milk B"].endswith("On trip")
    assert labels["Milk C"].endswith("Used before")
    assert labels["Milk D"].endswith("Bought")


def test_s2_suggestion_tap_validation_still_applies(client, app):
    """A tampered row (blank / over-long display name) can be suggested, but
    tapping it must still go through server validation, not crash."""
    db.session.add(Item(display_name="   ", normalized_name="blankish", is_staple=True))
    db.session.add(Item(display_name="L" * 150, normalized_name="longish", is_staple=True))
    db.session.commit()
    for typed in ("blank", "long"):
        name = suggested_names(client, typed)[0]
        r = tap_suggestion(client, name)
        assert r.status_code == 200
        assert r.headers.get("HX-Trigger") is None
        assert 'role="alert"' in r.get_data(as_text=True)
    assert counts()["trip_items"] == 0


# ---------------------------------------------------------------------------
# Stage 2: HTMX response headers
# ---------------------------------------------------------------------------


def test_s2_headers_on_successful_add(client, app):
    for page in ("pantry", "trip"):
        r = add(client, f"Thing {page}", page=page)
        assert r.status_code == 200
        assert r.headers.get("HX-Trigger") == "item-added"
        assert r.headers.get("HX-Retarget") == "#page-content"
        assert r.headers.get("HX-Reswap") == "outerHTML"
        assert "HX-Refresh" not in r.headers
        assert r.get_data(as_text=True).lstrip().startswith('<section id="page-content">')


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "\u200b"])
def test_s2_headers_on_validation_error(client, app, name):
    for page in ("pantry", "trip"):
        r = add(client, name, page=page)
        assert r.status_code == 200
        assert "HX-Trigger" not in r.headers  # typed text must stay
        assert r.headers.get("HX-Retarget") == "#page-content"
        assert r.headers.get("HX-Reswap") == "outerHTML"
        assert "HX-Refresh" not in r.headers
        assert 'role="alert"' in r.get_data(as_text=True)


def test_s2_headers_on_race_conflict_error(prod_client, app, inject_before_first_flush):
    inject_before_first_flush(lambda conn: conn.execute(
        "INSERT INTO item (display_name, normalized_name, category, is_staple, created_at) "
        "VALUES ('Milk', 'milk', 'Other', 1, '2024-01-01')"))
    r = add(prod_client, "Milk")
    assert r.status_code == 200
    assert "HX-Trigger" not in r.headers
    assert r.headers.get("HX-Retarget") == "#page-content"


def test_s2_headers_on_csrf_failure(csrf_app):
    client = csrf_app.test_client()
    client.get("/trip")
    for headers in (HX, {**HX, "X-CSRFToken": "garbage"}):
        r = client.post("/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                        headers=headers)
        assert r.status_code == 400
        assert r.headers.get("HX-Refresh") == "true"
        assert "HX-Trigger" not in r.headers
        assert "HX-Retarget" not in r.headers
        assert_no_leak(r)
    assert Item.query.count() == 0
    # The reloaded page shows the explanation once.
    body = client.get("/trip").get_data(as_text=True)
    assert "out of date" in body
    assert "out of date" not in client.get("/trip").get_data(as_text=True)


@pytest.mark.parametrize("method,path,status", [
    ("post", "/items/suggest", 405),
    ("get", "/items", 405),
    ("post", "/nope", 404),
    ("post", "/items/abc/edit", 404),
])
def test_s2_headers_on_404_405(prod_client, app, method, path, status):
    r = getattr(prod_client, method)(path, headers=HX)
    assert r.status_code == status
    assert r.headers.get("HX-Refresh") == "true"
    assert "HX-Trigger" not in r.headers
    assert_no_leak(r)
    r = getattr(prod_client, method)(path)
    assert r.status_code == status
    assert "HX-Refresh" not in r.headers


def test_s2_headers_on_500_during_add(prod_client, app, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(services, "add_item", boom)
    r = add(prod_client, "Milk")
    assert r.status_code == 500
    assert r.headers.get("HX-Refresh") == "true"
    assert "HX-Trigger" not in r.headers  # must not clear the typed text
    body = r.get_data(as_text=True)
    assert "secret internal detail" not in body
    assert_no_leak(r)


def test_s2_500_during_suggest_is_friendly(prod_client, app, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(services, "suggest_items", boom)
    r = prod_client.get("/items/suggest?name=mi", headers=HX)
    assert r.status_code == 500
    assert "secret internal detail" not in r.get_data(as_text=True)
    assert_no_leak(r)


# ---------------------------------------------------------------------------
# Stage 2: progress counts
# ---------------------------------------------------------------------------


def _db_progress():
    db.session.expire_all()
    trip = Trip.query.filter_by(status="active").first()
    if trip is None:
        return (0, 0)
    items = TripItem.query.filter_by(trip_id=trip.id).all()
    return (sum(1 for t in items if t.is_checked), len(items))


def _assert_progress_matches(client, response=None):
    expected = _db_progress()
    bodies = [trip_body(client)]
    if response is not None and ">Trip</h1>" in response.get_data(as_text=True):
        bodies.append(response.get_data(as_text=True))
    for body in bodies:
        if expected[1] == 0:
            assert progress_text(body) is None
        else:
            assert progress_text(body) == expected
            assert f'aria-valuenow="{expected[0]}"' in body
            assert f'aria-valuemax="{expected[1]}"' in body


def test_s2_progress_tracks_every_action(client, app):
    _assert_progress_matches(client)
    for name in ("Milk", "Eggs", "Bread", "Apples"):
        _assert_progress_matches(client, add(client, name, kind="once", page="trip"))
    ids = {ti.item.display_name: ti.id for ti in TripItem.query.all()}
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Milk']}/check", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Milk']}/check", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Eggs']}/check", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Eggs']}/undo", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Eggs']}/undo", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Bread']}/remove", headers=HX))
    _assert_progress_matches(client, client.post(f"/trip-items/{ids['Milk']}/remove", headers=HX))
    assert progress_text(trip_body(client)) == (1, 3)
    # Adding from Pantry via "Running low" and from the Pantry bar.
    milk_item = Item.query.filter_by(display_name="Bread").one()
    milk_item.is_staple = True
    db.session.commit()
    _assert_progress_matches(client, client.post(f"/items/{milk_item.id}/running-low", headers=HX))
    _assert_progress_matches(client, add(client, "Soap", kind="once", page="pantry"))
    trip_id = Trip.query.filter_by(status="active").one().id
    _assert_progress_matches(client, client.post(f"/trips/{trip_id}/finish",
                                                 data={"carry_over": "1"}, headers=HX))
    assert progress_text(trip_body(client)) == (0, 4)
    trip_id = Trip.query.filter_by(status="active").one().id
    _assert_progress_matches(client, client.post(f"/trips/{trip_id}/finish", data={},
                                                 headers=HX))
    assert progress_text(trip_body(client)) is None


def test_s2_progress_all_done_state(client, app):
    add(client, "Milk", kind="once", page="trip")
    ti = TripItem.query.one()
    body = client.post(f"/trip-items/{ti.id}/check", headers=HX).get_data(as_text=True)
    assert progress_text(body) == (1, 1)
    assert progress_percent(body) == 100
    assert "Everything's in the cart" in body or "Everything&#39;s in the cart" in body


@pytest.mark.parametrize("done,total", [(199, 200), (299, 300), (995, 1000)])
def test_s2_progress_bar_full_only_when_everything_done(done, total):
    """BUG: round() turns 299 of 300 into a 100%-wide bar while an item is
    still left. The bar must not look finished when it isn't."""
    _, _, percent = services.trip_progress([None] * (total - done), [None] * done)
    assert percent < 100


def test_s2_progress_bar_width_on_trip_page_not_full_with_items_left(client, app):
    """Same bug, end to end: 199 of 200 done renders a 100% bar."""
    trip = Trip(status="active")
    db.session.add(trip)
    db.session.flush()
    for i in range(200):
        item = Item(display_name=f"Item {i:03}", normalized_name=f"item {i:03}")
        db.session.add(item)
        db.session.flush()
        db.session.add(TripItem(trip_id=trip.id, item_id=item.id, is_checked=i > 0,
                                checked_at=services.utc_now() if i > 0 else None))
    db.session.commit()
    body = trip_body(client)
    assert progress_text(body) == (199, 200)
    assert progress_percent(body) < 100


def test_s2_concurrent_check_offs_progress_matches_db(live_server, tmp_path):
    """Many different items checked off at once: whatever the interleaving,
    the page afterwards must agree with the database."""
    cookies, headers = _live_session(live_server)
    for i in range(12):
        requests.post(f"{live_server}/items", data={"name": f"Item {i}", "kind": "once",
                                                    "page": "trip"},
                      cookies=cookies, headers=headers, timeout=10)
    ids = [row[0] for row in _sql(tmp_path, "SELECT id FROM trip_item")]
    barrier = threading.Barrier(len(ids))

    def one(trip_item_id):
        barrier.wait()
        return requests.post(f"{live_server}/trip-items/{trip_item_id}/check",
                             cookies=cookies, headers=headers, timeout=30)

    with ThreadPoolExecutor(len(ids)) as pool:
        responses = list(pool.map(one, ids))
    assert all(r.status_code == 200 for r in responses)
    checked = _sql(tmp_path, "SELECT COUNT(*) FROM trip_item WHERE is_checked=1")[0][0]
    purchases = _sql(tmp_path, "SELECT COUNT(*) FROM purchase_history")[0][0]
    assert checked == purchases == 12
    body = requests.get(f"{live_server}/trip", cookies=cookies, timeout=10).text
    assert progress_text(body) == (12, 12)


# ---------------------------------------------------------------------------
# Stage 2: category groups with tampered data
# ---------------------------------------------------------------------------


def _group_headers(body):
    """[(category, count)] for each to-buy group header, in page order."""
    return [(htmllib.unescape(m.group(1)).strip(), int(m.group(2))) for m in re.finditer(
        r'<h2 class="sticky[^"]*">\s*(.*?)\s*<span[^>]*>· (\d+)</span>', body, re.S)]


@pytest.mark.parametrize("bad", ["produce", "PRODUCE", " Produce", "Produce ", "",
                                 "<script>alert(1)</script>", "X" * 5000, "Dairy\x00",
                                 "Other\u200b", "In the cart", "🥛"])
def test_s2_tampered_category_shown_under_other(client, app, bad):
    add(client, "Milk", kind="once", page="trip")
    add(client, "Apples", kind="once", page="trip")
    milk = Item.query.filter_by(display_name="Milk").one()
    apples = Item.query.filter_by(display_name="Apples").one()
    apples.category = "Produce"
    db.session.commit()
    db.session.execute(db.text("UPDATE item SET category = :c WHERE id = :i"),
                       {"c": bad, "i": milk.id})
    db.session.commit()
    body = trip_body(client)
    assert _group_headers(body) == [("Produce", 1), ("Other", 1)]
    assert progress_text(body) == (0, 2)
    assert "<script>alert(1)</script>" not in body
    for path in ("/pantry", f"/items/suggest?name=mi"):
        r = client.get(path)
        assert r.status_code == 200
        assert "<script>alert(1)</script>" not in r.get_data(as_text=True)


def test_s2_groups_follow_default_order_and_hide_empty(client, app):
    order = list(services.CATEGORIES)
    for i, category in enumerate(reversed(order)):
        if category == "Meat":
            continue
        add(client, f"Thing {i}", kind="once", page="trip")
        item = Item.query.filter_by(display_name=f"Thing {i}").one()
        item.category = category
        db.session.commit()
    headers = _group_headers(trip_body(client))
    assert [h[0] for h in headers] == [c for c in order if c != "Meat"]
    assert all(count == 1 for _, count in headers)


def test_s2_checked_items_not_in_groups(client, app):
    add(client, "Milk", kind="once", page="trip")
    add(client, "Eggs", kind="once", page="trip")
    ti = TripItem.query.join(Item).filter(Item.display_name == "Milk").one()
    body = client.post(f"/trip-items/{ti.id}/check", headers=HX).get_data(as_text=True)
    assert _group_headers(body) == [("Dairy", 1)]  # Corrected in Stage 4: new items now get a guessed category (spec: "Assign every item a default category"); before Stage 4 this was "Other".
    cart = body.split("In the cart", 1)[1]
    assert "Milk" in cart and "Eggs" not in cart


# ---------------------------------------------------------------------------
# Stage 2: big lists
# ---------------------------------------------------------------------------


def _big_trip(n, checked=0):
    trip = Trip(status="active")
    db.session.add(trip)
    db.session.flush()
    for i in range(n):
        item = Item(display_name=f"Item {i:04} " + "🥛" * (i % 5),
                    normalized_name=services.normalize_name(f"Item {i:04} " + "🥛" * (i % 5)),
                    category=services.CATEGORIES[i % len(services.CATEGORIES)],
                    is_staple=i % 2 == 0)
        db.session.add(item)
        db.session.flush()
        db.session.add(TripItem(trip_id=trip.id, item_id=item.id, is_checked=i < checked,
                                checked_at=services.utc_now() if i < checked else None))
    db.session.commit()
    return trip


def test_s2_trip_with_300_items_renders(prod_client, app):
    _big_trip(300, checked=100)
    r = prod_client.get("/trip")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert progress_text(body) == (100, 300)
    assert body.count('aria-label="Check off ') == 200
    assert body.count('aria-label="Undo ') == 100
    assert sum(count for _, count in _group_headers(body)) == 200
    assert "Carry 200 unchecked items" in body
    # HTMX partial after an action also copes.
    ti = TripItem.query.filter_by(is_checked=False).first()
    r = prod_client.post(f"/trip-items/{ti.id}/check", headers=HX)
    assert r.status_code == 200
    assert progress_text(r.get_data(as_text=True)) == (101, 300)
    # Pantry and suggestions too.
    assert prod_client.get("/pantry").status_code == 200
    _, buttons = suggest(prod_client, "item")
    assert len(buttons) == 6


def test_s2_finish_300_item_trip_with_carry_over(prod_client, app):
    trip = _big_trip(300, checked=150)
    r = prod_client.post(f"/trips/{trip.id}/finish", data={"carry_over": "1"}, headers=HX)
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "150 carried" in body
    assert progress_text(body) == (0, 150)


def test_s2_suggest_with_many_matches_limited_and_ordered(client, app):
    for i in range(300):
        one_off(f"Zmilk {i:03}")
        one_off(f"Milk {i:03}")
    names = suggested_names(client, "milk")
    assert names == [f"Milk {i:03}" for i in range(6)]


# ---------------------------------------------------------------------------
# Stage 2: Stage 1 invariants after the redesign
# ---------------------------------------------------------------------------


def test_s2_suggestion_tap_requires_csrf(csrf_app):
    client = csrf_app.test_client()
    html = client.get("/trip").get_data(as_text=True)
    token = re.search(r'"X-CSRFToken": "([^"]+)"', html).group(1)
    client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                headers={**HX, "X-CSRFToken": token})
    _, buttons = suggest(client, "mi")
    name = json.loads(buttons[0]["attrs"]["hx-vals"])["name"]
    r = client.post("/items", data={"name": name, "kind": "once", "page": "trip"}, headers=HX)
    assert r.status_code == 400
    assert TripItem.query.count() == 0
    r = client.post("/items", data={"name": name, "kind": "once", "page": "trip"},
                    headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 200
    assert TripItem.query.count() == 1


def test_s2_every_rendered_form_has_csrf_and_body_sends_header(client, app):
    _big_trip(30, checked=10)
    for path in ("/pantry", "/trip"):
        body = client.get(path).get_data(as_text=True)
        assert re.search(r"<body[^>]*hx-headers='\{\"X-CSRFToken\": \"[^\"]+\"\}'", body)
        forms = re.findall(r"<form\b.*?</form>", body, re.S)
        assert forms
        for form in forms:
            if 'method="post"' in form:
                assert 'name="csrf_token"' in form
    # Suggestion buttons post with htmx; the add form they sit in has a token.
    assert "hx-post" in client.get("/items/suggest?name=item").get_data(as_text=True)


def test_s2_no_state_change_via_get(client, app):
    staple("Milk")
    before = counts()
    for path in ("/items/suggest?name=Milk", "/items?name=Eggs", "/trip", "/pantry",
                 "/items/1/running-low", "/trips/1/finish"):
        client.get(path)
    assert counts() == before


def test_s2_pages_have_add_bar_and_nav(client, app):
    for path, tab in (("/pantry", "pantry"), ("/trip", "trip")):
        body = client.get(path).get_data(as_text=True)
        assert 'id="add-form"' in body
        assert f'name="page" value="{tab}"' in body
        assert 'aria-current="page"' in body
        assert 'id="suggestions"' in body


# ---------------------------------------------------------------------------
# Stage 2: real browser (Playwright + real htmx, CSRF on) for suggestion taps
# ---------------------------------------------------------------------------


@pytest.fixture
def s2_page(browser, live_server):
    context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True,
                                  has_touch=True, base_url=live_server)
    pg = context.new_page()
    pg.set_default_timeout(10_000)
    yield pg
    context.close()


def _seed_staples(base, names):
    cookies, headers = _live_session(base)
    for name in names:
        r = requests.post(f"{base}/items", data={"name": name, "kind": "staple",
                                                 "page": "pantry"},
                          cookies=cookies, headers=headers, timeout=10)
        assert r.status_code == 200


def _type_and_wait_for_suggestions(page, text):
    box = page.get_by_label("Item name")
    box.fill("")
    box.press_sequentially(text, delay=20)
    page.locator("#suggestions button").first.wait_for()
    return box


def _wait_for_sql(tmp_path, query, expected, timeout=5.0):
    import time
    deadline = time.monotonic() + timeout
    while True:
        rows = _sql(tmp_path, query)
        if rows == expected or time.monotonic() > deadline:
            return rows
        time.sleep(0.05)


@pytest.mark.parametrize("payload", ["' onmouseover='window.__xss=1",
                                     '"}, "name": "pwned',
                                     "</script><img src=x onerror=window.__xss=1>",
                                     "js:window.__xss=1"])
def test_s2_ui_tap_malicious_suggestion_posts_exact_name(s2_page, live_server, tmp_path,
                                                         payload):
    """Real htmx decodes hx-vals: the exact stored name is posted (no
    breakout, no JS evaluation), and no duplicate is created."""
    _seed_staples(live_server, [payload])
    page = s2_page
    page.goto("/trip")
    _type_and_wait_for_suggestions(page, payload[:2])
    page.locator("#suggestions button").first.hover()
    page.locator("#suggestions button").first.click()
    assert _wait_for_sql(tmp_path, "SELECT COUNT(*) FROM trip_item", [(1,)]) == [(1,)]
    assert page.evaluate("window.__xss") is None
    assert _sql(tmp_path, "SELECT display_name FROM item") == [(payload,)]


def test_s2_ui_suggestion_tap_updates_list_and_shows_toast(s2_page, live_server, tmp_path):
    """BUG: tapping a suggestion saves the item, but the Trip list is never
    refreshed and no toast appears (the screen still says the trip is empty
    until a manual reload).

    Cause: the response carries HX-Trigger: item-added. htmx fires it BEFORE
    resolving HX-Retarget; the add bar's hx-on:item-added handler empties
    #suggestions, detaching the tapped button, and htmx then looks up
    "#page-content" relative to that detached button and finds nothing, so
    the swap is dropped.
    """
    _seed_staples(live_server, ["Milk"])
    page = s2_page
    page.goto("/trip")
    expect(page.locator("#page-content")).to_contain_text("Your trip is empty")
    box = _type_and_wait_for_suggestions(page, "mi")
    page.locator("#suggestions button").first.click()
    assert _wait_for_sql(tmp_path, "SELECT COUNT(*) FROM trip_item", [(1,)]) == [(1,)]
    # Success clears the text box and the suggestions...
    expect(box).to_have_value("", timeout=3000)
    # ...and the list + feedback must show the added item.
    expect(page.locator("#page-content")).to_contain_text("0 of 1 done", timeout=3000)
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible(timeout=1000)
    expect(page.locator("#page-content [role=status]")).to_contain_text("Added Milk",
                                                                        timeout=1000)


def test_s2_ui_suggestion_tap_in_pantry_updates_list(s2_page, live_server, tmp_path):
    """Same bug on the Pantry tab: re-adding a removed staple via its
    suggestion saves it, but Pantry keeps showing the old list."""
    _seed_staples(live_server, ["Milk"])
    cookies, headers = _live_session(live_server)
    item_id = _sql(tmp_path, "SELECT id FROM item")[0][0]
    requests.post(f"{live_server}/items/{item_id}/remove", cookies=cookies, headers=headers,
                  timeout=10)
    page = s2_page
    page.goto("/pantry")
    expect(page.locator("#page-content")).to_contain_text("No staples yet")
    _type_and_wait_for_suggestions(page, "mi")
    page.locator("#suggestions button").first.click()
    assert _wait_for_sql(tmp_path, "SELECT is_staple FROM item", [(1,)]) == [(1,)]
    expect(page.locator("#page-content")).to_contain_text("1 staple", timeout=3000)


def test_s2_ui_suggestion_tap_uses_suggested_name_not_typed_text(s2_page, live_server,
                                                                  tmp_path):
    _seed_staples(live_server, ["Milk", "Mild Salsa"])
    page = s2_page
    page.goto("/trip")
    page.locator("label", has_text="Just this once").click()
    _type_and_wait_for_suggestions(page, "mil")
    page.locator("#suggestions button", has_text="Mild Salsa").click()
    query = "SELECT i.display_name FROM trip_item t JOIN item i ON i.id=t.item_id"
    assert _wait_for_sql(tmp_path, query, [("Mild Salsa",)]) == [("Mild Salsa",)]
    assert _sql(tmp_path, "SELECT COUNT(*) FROM item")[0][0] == 2
    # The Staple / Just this once choice is remembered.
    assert page.locator("input[name=kind][value=once]").is_checked()


def test_s2_ui_suggestion_tap_error_keeps_typed_text(s2_page, live_server, tmp_path):
    """A tampered over-long name is suggested; tapping it fails validation,
    so the typed text must stay and an error is shown."""
    _seed_staples(live_server, ["Placeholder"])
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.execute("UPDATE item SET display_name=?, normalized_name='longish'", ("L" * 150,))
    conn.commit()
    conn.close()
    page = s2_page
    page.goto("/trip")
    box = _type_and_wait_for_suggestions(page, "long")
    old = page.locator("#page-content").element_handle()
    page.locator("#suggestions button").first.click()
    page.wait_for_function("el => !el.isConnected", arg=old)
    assert box.input_value() == "long"
    assert page.locator("#page-content [role=alert]").count() == 1
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip_item")[0][0] == 0


# ===========================================================================
# ===========================================================================
# STAGE 3 BREAKER TESTS
# Location + multi-store lookup: /stores, /stores/nearby, /stores/choose-nearby,
# /stores/<id>/choose, /stores/manual, /stores/<id>/favorite, store_finder.
# The real Overpass API is never called (conftest blocks it; fake_overpass or
# a fake http_session.post supply the answers). Failing tests here are
# regression tests for real bugs (correct behaviour is asserted).
# ===========================================================================
# ===========================================================================

import math  # noqa: E402

import store_finder  # noqa: E402
from conftest import overpass_shop  # noqa: E402

# Where "I" am in these tests. Stores are placed by meters north of here.
S3_LAT, S3_LON = 40.0, -74.0
METERS_PER_DEGREE_LAT = 111_195


def s3_north(meters):
    return S3_LAT + meters / METERS_PER_DEGREE_LAT


def s3_shop(osm_id, name, meters_north, element_type="node", **tags):
    return overpass_shop(element_type, osm_id, name, s3_north(meters_north), S3_LON, **tags)


def s3_locate(client, latitude=S3_LAT, longitude=S3_LON, accuracy=None, headers=HX, **extra):
    data = {"latitude": latitude, "longitude": longitude, **extra}
    if accuracy is not None:
        data["accuracy"] = accuracy
    data = {k: v for k, v in data.items() if v is not None}
    return client.post("/stores/nearby", data=data, headers=headers)


def s3_nearby_forms(body):
    """(action, osm_id-or-None) for each store button in the "Near you" list."""
    forms = re.findall(r'<form hx-post="([^"]+)"[^>]*>(.*?)</form>', body, flags=re.S)
    out = []
    for action, inner in forms:
        m = re.search(r'name="osm_id" value="([^"]*)"', inner)
        out.append((action, htmllib.unescape(m.group(1)) if m else None))
    return out


def s3_auto_picked(response):
    return response.headers.get("HX-Redirect") == "/trip"


def s3_new_store(name, osm_id=None, **fields):
    store = Store(name=name, osm_id=osm_id, **fields)
    db.session.add(store)
    db.session.commit()
    return store


def s3_trip_item(name):
    """A staple on the active trip; returns the TripItem id."""
    item = staple(name)
    trip = services.get_or_create_active_trip()
    db.session.commit()
    ti = TripItem(trip_id=trip.id, item_id=item.id)
    db.session.add(ti)
    db.session.commit()
    return ti.id


# ---------------------------------------------------------------------------
# Stage 3: browser location problems
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("problem", ["denied", "unavailable", "timeout", "insecure", "unsupported",
                                     "<script>alert(1)</script>", "x" * 10_000, "\x00"])
def test_s3_location_problem_is_friendly_and_never_searches(prod_client, app, fake_overpass, problem):
    calls = fake_overpass([s3_shop(1, "FreshWay", 10)])
    # Even if coordinates are sent along with a problem, no search happens.
    r = prod_client.post("/stores/nearby", data={"problem": problem, "latitude": S3_LAT,
                                                  "longitude": S3_LON, "accuracy": 5}, headers=HX)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert calls == []
    assert "Pick a store above, or add one below." in body
    assert "<script>alert(1)</script>" not in body
    assert problem not in body or problem in ("denied", "unavailable", "timeout", "insecure", "unsupported")
    assert Store.query.count() == 0
    assert_no_leak(r)
    # The manual picker is still there.
    page = prod_client.get("/stores").get_data(as_text=True)
    assert 'action="/stores/manual"' in page


@pytest.mark.parametrize("problem,retry", [("denied", True), ("timeout", True), ("unavailable", True),
                                           ("insecure", False), ("unsupported", False)])
def test_s3_retry_button_only_when_retry_can_help(client, app, problem, retry):
    body = client.post("/stores/nearby", data={"problem": problem}, headers=HX).get_data(as_text=True)
    assert ("data-find-nearby" in body) is retry


# ---------------------------------------------------------------------------
# Stage 3: bad coordinates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lat,lon", [
    (None, None), (None, "-74"), ("40", None), ("", ""), ("abc", "def"), ("40", "abc"),
    ("nan", "-74"), ("NaN", "NaN"), ("inf", "-74"), ("40", "-inf"), ("Infinity", "-74"),
    ("1e309", "-74"), ("91", "-74"), ("-90.0001", "-74"), ("40", "180.5"), ("40", "-181"),
    ("0x10", "-74"), ("40,5", "-74"), ("4" * 5000, "-74"), ("<script>", "-74"), ("True", "False"),
])
def test_s3_bad_coordinates_friendly_and_no_search(prod_client, app, fake_overpass, lat, lon):
    calls = fake_overpass([s3_shop(1, "FreshWay", 10)])
    r = s3_locate(prod_client, lat, lon, accuracy=5)
    assert r.status_code == 200
    assert calls == []
    assert "location doesn" in r.get_data(as_text=True)
    assert not s3_auto_picked(r)
    assert Store.query.count() == 0
    assert_no_leak(r)


def test_s3_edge_but_valid_coordinates_search(client, app, fake_overpass):
    calls = fake_overpass([])
    for lat, lon in [("90", "180"), ("-90", "-180"), ("0", "0"), (" 40.0 ", " -74.0 "), ("4e1", "-7.4e1")]:
        r = s3_locate(client, lat, lon)
        assert r.status_code == 200
        assert "No grocery stores found" in r.get_data(as_text=True)
    assert len(calls) >= 1


def test_s3_coordinates_in_url_query_are_ignored(client, app, fake_overpass):
    calls = fake_overpass([s3_shop(1, "FreshWay", 10)])
    r = client.post(f"/stores/nearby?latitude={S3_LAT}&longitude={S3_LON}&accuracy=5", headers=HX)
    assert calls == []
    assert "location doesn" in r.get_data(as_text=True)
    assert Store.query.count() == 0


def test_s3_duplicated_coordinate_params_use_one_value_without_crash(client, app, fake_overpass):
    calls = fake_overpass([s3_shop(1, "FreshWay", 500)])
    from werkzeug.datastructures import MultiDict
    r = client.post("/stores/nearby", headers=HX, data=MultiDict([
        ("latitude", str(S3_LAT)), ("latitude", "abc"), ("longitude", str(S3_LON)),
        ("longitude", "999"), ("accuracy", "5"), ("accuracy", "nan")]))
    assert r.status_code == 200
    assert calls == [(S3_LAT, S3_LON)]
    assert "FreshWay" in r.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/stores/nearby", "/stores/choose-nearby", "/stores/manual",
                                  "/stores/1/choose", "/stores/1/favorite"])
def test_s3_get_on_store_posts_is_friendly_405(prod_client, app, path):
    r = prod_client.get(path)
    assert r.status_code == 405
    assert_no_leak(r)


# ---------------------------------------------------------------------------
# Stage 3: accuracy and automatic selection
# ---------------------------------------------------------------------------


def _clear_case():
    # Nearest store 20 m away, next one 1 km away: auto-pick if accuracy is good.
    return [s3_shop(1, "FreshWay", 20), s3_shop(2, "Far Mart", 1000)]


@pytest.mark.parametrize("accuracy", ["0", "5", "100", "100.0"])
def test_s3_good_accuracy_auto_picks(client, app, fake_overpass, accuracy):
    fake_overpass(_clear_case())
    r = s3_locate(client, accuracy=accuracy)
    assert s3_auto_picked(r)
    assert services.get_current_store().osm_id == "node/1"


@pytest.mark.parametrize("accuracy", [None, "", "abc", "100.01", "101", "5000", "inf", "1e309",
                                      "Infinity"])
def test_s3_unknown_or_poor_accuracy_asks(client, app, fake_overpass, accuracy):
    fake_overpass(_clear_case())
    r = s3_locate(client, accuracy=accuracy)
    assert not s3_auto_picked(r)
    assert "FreshWay" in r.get_data(as_text=True)
    assert Store.query.count() == 0


@pytest.mark.parametrize("accuracy", ["nan", "NaN", "-nan"])
def test_s3_nan_accuracy_must_not_auto_pick(client, app, fake_overpass, accuracy):
    """BUG: accuracy=NaN passes `accuracy > 100` (False) and max(100, nan) == 100,
    so a NaN accuracy is treated as precise and a store is auto-picked."""
    fake_overpass(_clear_case())
    r = s3_locate(client, accuracy=accuracy)
    assert not s3_auto_picked(r)
    assert Store.query.count() == 0


@pytest.mark.parametrize("accuracy", ["-1", "-500", "-inf"])
def test_s3_negative_accuracy_must_not_auto_pick(client, app, fake_overpass, accuracy):
    """BUG: a negative accuracy is impossible (Geolocation accuracy is >= 0),
    so it is not a known accuracy, but it passes the <= 100 m check."""
    fake_overpass(_clear_case())
    r = s3_locate(client, accuracy=accuracy)
    assert not s3_auto_picked(r)
    assert Store.query.count() == 0


def test_s3_two_stores_very_close_together_asks(client, app, fake_overpass):
    fake_overpass([s3_shop(1, "FreshWay", 10), s3_shop(2, "Corner Deli", 15)])
    r = s3_locate(client, accuracy=1)
    assert not s3_auto_picked(r)
    body = r.get_data(as_text=True)
    assert "FreshWay" in body and "Corner Deli" in body
    assert Store.query.count() == 0


def test_s3_gap_smaller_than_accuracy_asks(client, app, fake_overpass):
    # Gap 150 m >= 100 m, but accuracy 99 m... and nearest at 10 m: auto-picks.
    fake_overpass([s3_shop(1, "FreshWay", 10), s3_shop(2, "Other", 160)])
    assert s3_auto_picked(s3_locate(client, accuracy=99))
    store_finder.clear_cache()
    db.session.query(Trip).delete()
    db.session.query(Store).delete()
    db.session.commit()
    # Gap 95 m < 100 m: asks even with perfect accuracy.
    fake_overpass([s3_shop(1, "FreshWay", 10), s3_shop(2, "Other", 105)])
    assert not s3_auto_picked(s3_locate(client, accuracy=0))


def test_s3_nearest_store_too_far_asks_even_if_alone(client, app, fake_overpass):
    fake_overpass([s3_shop(1, "FreshWay", 201)])
    assert not s3_auto_picked(s3_locate(client, accuracy=1))


def test_s3_auto_pick_message_escapes_store_name(client, app, fake_overpass):
    fake_overpass([s3_shop(1, "<img src=x onerror=alert(1)>", 10)])
    r = s3_locate(client, accuracy=5)
    assert s3_auto_picked(r)
    body = client.get("/trip").get_data(as_text=True)
    assert "<img src=x" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body


# ---------------------------------------------------------------------------
# Stage 3: duplicates and same-name branches
# ---------------------------------------------------------------------------


def test_s3_same_name_far_apart_both_listed(client, app, fake_overpass):
    fake_overpass([s3_shop(1, "ShopRite", 300, brand="ShopRite"),
                   s3_shop(2, "ShopRite", 900, brand="ShopRite"),
                   s3_shop(3, "shoprite", 1500, brand="Shop-Rite")])
    forms = s3_nearby_forms(s3_locate(client).get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/1", "node/2", "node/3"]


def test_s3_same_name_just_over_75m_kept_just_under_merged(client, app, fake_overpass):
    fake_overpass([s3_shop(1, "FreshWay", 100), s3_shop(2, "FreshWay", 180),   # 80 m apart
                   s3_shop(3, "Deli", 400), s3_shop(4, "DELI", 470)])           # 70 m apart
    forms = s3_nearby_forms(s3_locate(client).get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/1", "node/2", "node/3"]


def test_s3_same_osm_id_twice_listed_once(client, app, fake_overpass):
    fake_overpass([s3_shop(7, "FreshWay", 300), s3_shop(7, "FreshWay", 300),
                   s3_shop(7, "FreshWay Renamed", 305)])
    forms = s3_nearby_forms(s3_locate(client).get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/7"]


def test_s3_node_and_way_of_same_shop_listed_once_closer_kept(client, app, fake_overpass):
    fake_overpass([s3_shop(9, "Fresh  Way ", 340, element_type="way"),
                   s3_shop(9, "fresh way", 300, element_type="node")])
    forms = s3_nearby_forms(s3_locate(client).get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/9"]


def test_s3_duplicate_copy_does_not_block_auto_pick(client, app, fake_overpass):
    # The shop is mapped twice (point + building), 30 m apart. That is ONE
    # store, so with the next store far away it is still a clear pick.
    fake_overpass([s3_shop(1, "FreshWay", 10), s3_shop(1, "FreshWay", 40, element_type="way"),
                   s3_shop(2, "Far Mart", 1500)])
    r = s3_locate(client, accuracy=5)
    assert s3_auto_picked(r)
    assert Store.query.count() == 1


# ---------------------------------------------------------------------------
# Stage 3: Overpass failures (fake HTTP layer, never the real API)
# ---------------------------------------------------------------------------


def _fake_response(status=200, body=b"", content_type="application/json"):
    resp = requests.Response()
    resp.status_code = status
    resp._content = body if isinstance(body, bytes) else body.encode()
    resp.headers["Content-Type"] = content_type
    resp.url = store_finder.OVERPASS_URL
    resp.encoding = "utf-8"
    return resp


@pytest.fixture
def fake_http(monkeypatch):
    """Replace the shared Overpass session's post() with a canned answer."""
    calls = []

    def install(answer):
        def post(url, **kwargs):
            calls.append((url, kwargs))
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(store_finder.http_session, "post", post)
        return calls

    return install


OVERPASS_FAILURES = [
    requests.Timeout("slow"),
    requests.ConnectTimeout("slow connect"),
    requests.ReadTimeout("slow read"),
    requests.ConnectionError("down"),
    requests.exceptions.SSLError("bad cert"),
    requests.exceptions.ChunkedEncodingError("cut off"),
    requests.exceptions.ContentDecodingError("bad gzip"),
    requests.exceptions.TooManyRedirects("loop"),
    _fake_response(429, b'{"remark": "rate limited"}'),
    _fake_response(504, b"<html><body>Gateway Timeout</body></html>", "text/html"),
    _fake_response(500, b""),
    _fake_response(200, b"<html><body>Error: runtime error</body></html>", "text/html"),
    _fake_response(200, b""),
    _fake_response(200, b"\xff\xfe\x00garbage"),
    _fake_response(200, b"[]"),
    _fake_response(200, b"null"),
    _fake_response(200, b'"elements"'),
    _fake_response(200, b"12"),
    _fake_response(200, b"{}"),
    _fake_response(200, b'{"elements": null}'),
    _fake_response(200, b'{"elements": {"0": {}}}'),
    _fake_response(200, b'{"elements": "node/1"}'),
    _fake_response(200, b'{"elements": [], "remark": "runtime error: Query timed out"}'[:20]),
    _fake_response(200, b"NaN"),
]


@pytest.mark.parametrize("answer", OVERPASS_FAILURES, ids=lambda a: repr(a)[:40])
def test_s3_overpass_failure_is_friendly(prod_client, app, fake_http, answer):
    fake_http(answer)
    r = s3_locate(prod_client, accuracy=5)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "Pick a store above, or add one below." in body
    assert "data-find-nearby" in body  # can retry
    assert_no_leak(r)
    assert prod_client.get("/stores").status_code == 200


def test_s3_overpass_failure_is_not_cached(client, app, fake_http):
    fake_http(requests.Timeout("slow"))
    assert "took too long" in s3_locate(client).get_data(as_text=True)
    good = json.dumps({"elements": [s3_shop(1, "FreshWay", 300)]}).encode()
    calls = fake_http(_fake_response(200, good))
    assert "FreshWay" in s3_locate(client).get_data(as_text=True)
    assert len(calls) == 2  # the failure was retried, not served from cache


def test_s3_overpass_request_shape(client, app, fake_http):
    calls = fake_http(_fake_response(200, b'{"elements": []}'))
    s3_locate(client, latitude="40.1234567", longitude="-74.7654321")
    (url, kwargs), = calls
    assert url == store_finder.OVERPASS_URL
    assert "40.1234567" not in url and "?" not in url  # coordinates in the POST body
    assert 0 < kwargs["timeout"] <= 15
    query = kwargs["data"]["data"]
    for shop in ("supermarket", "grocery", "convenience", "greengrocer", "wholesale"):
        assert shop in query
    assert "around:2000" in query


def test_s3_json_with_nan_and_huge_numbers_skipped(prod_client, app, fake_http):
    body = (b'{"elements": [{"type": "node", "id": 1, "lat": NaN, "lon": 1, "tags": {"name": "A"}},'
            b'{"type": "node", "id": 2, "lat": 1e999, "lon": 1, "tags": {"name": "B"}},'
            b'{"type": "node", "id": 3, "lat": 40.003, "lon": -74.0, "tags": {"name": "Good"}}]}')
    fake_http(_fake_response(200, body))
    r = s3_locate(prod_client)
    assert r.status_code == 200
    assert [osm for _, osm in s3_nearby_forms(r.get_data(as_text=True))] == ["node/3"]


def test_s3_huge_integer_coordinate_in_element_is_skipped(prod_client, app, fake_overpass):
    """BUG: an element whose lat is a huge JSON integer (e.g. 400 digits) makes
    math.isnan() raise OverflowError in store_finder._is_valid_coordinate, so
    the whole search crashes with a 500 instead of skipping that element."""
    bad = {"type": "node", "id": 1, "lat": 10 ** 400, "lon": -74.0, "tags": {"name": "Broken"}}
    fake_overpass([bad, s3_shop(2, "FreshWay", 300)])
    r = s3_locate(prod_client)
    assert r.status_code == 200
    assert [osm for _, osm in s3_nearby_forms(r.get_data(as_text=True))] == ["node/2"]
    assert_no_leak(r)


MALFORMED_ELEMENTS = [
    None, 5, "node/1", [], {}, {"type": "node"}, {"tags": None}, {"tags": "name=X"},
    {"type": "node", "id": 50, "lat": 40.0, "lon": -74.0},                       # no tags
    {"type": "node", "id": 51, "lat": 40.0, "lon": -74.0, "tags": {}},           # no name
    {"type": "node", "id": 52, "lat": 40.0, "lon": -74.0, "tags": {"name": 123}},
    {"type": "node", "id": 53, "lat": 40.0, "lon": -74.0, "tags": {"name": ["X"]}},
    {"type": "node", "id": 54, "lat": 40.0, "lon": -74.0, "tags": {"name": "   "}},
    {"type": "node", "id": 55, "lat": "40.0", "lon": -74.0, "tags": {"name": "StrLat"}},
    {"type": "node", "id": 56, "lat": None, "lon": -74.0, "tags": {"name": "NoneLat"}},
    {"type": "node", "id": 57, "lat": True, "lon": -74.0, "tags": {"name": "BoolLat"}},
    {"type": "node", "id": 58, "lat": 91.0, "lon": -74.0, "tags": {"name": "BigLat"}},
    {"type": "node", "id": 59, "lat": 40.0, "lon": 181, "tags": {"name": "BigLon"}},
    {"type": "node", "id": 60, "lat": float("inf"), "lon": 1, "tags": {"name": "InfLat"}},
    {"type": "way", "id": 61, "tags": {"name": "NoCenter"}},
    {"type": "way", "id": 62, "center": "40,-74", "tags": {"name": "StrCenter"}},
    {"type": "way", "id": 63, "center": {"lat": 40.0}, "tags": {"name": "HalfCenter"}},
    {"type": "area", "id": 64, "lat": 40.0, "lon": -74.0, "tags": {"name": "AreaType"}},
    {"id": 65, "lat": 40.0, "lon": -74.0, "tags": {"name": "NoType"}},
    {"type": "node", "lat": 40.0, "lon": -74.0, "tags": {"name": "NoId"}},
    {"type": "node", "id": "66", "lat": 40.0, "lon": -74.0, "tags": {"name": "StrId"}},
    {"type": "node", "id": 67.0, "lat": 40.0, "lon": -74.0, "tags": {"name": "FloatId"}},
    {"type": "node", "id": None, "lat": 40.0, "lon": -74.0, "tags": {"name": "NoneId"}},
]


def test_s3_malformed_elements_skipped_individually(prod_client, app, fake_overpass):
    fake_overpass(MALFORMED_ELEMENTS + [s3_shop(1, "FreshWay", 300)])
    r = s3_locate(prod_client, accuracy=5)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert [osm for _, osm in s3_nearby_forms(body)] == ["node/1"]
    assert_no_leak(r)


@pytest.mark.parametrize("bad_id", [True, False, -5, 10 ** 20])
def test_s3_element_with_unusable_id_is_skipped(prod_client, app, fake_overpass, bad_id):
    """BUG: parse_store accepts any int as the OSM id, including bool True
    ("node/True"), negatives ("node/-5") and ids longer than 19 digits. The
    store is listed, but choosing it fails ("That store couldn't be found")
    because save_nearby_store's OSM_ID_PATTERN rejects it. A bad element
    should be skipped, not shown as a broken button."""
    bad = {"type": "node", "id": bad_id, "lat": s3_north(250), "lon": S3_LON,
           "tags": {"name": "Broken Id"}}
    fake_overpass([bad, s3_shop(1, "FreshWay", 300)])
    r = s3_locate(prod_client)
    forms = s3_nearby_forms(r.get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/1"]


def test_s3_bad_id_element_nearest_does_not_break_auto_pick(prod_client, app, fake_overpass):
    """BUG (same root cause): if the unusable element is the clear nearest
    store, locate_store tries to save it, GroceryError replaces the whole
    picker with "That store couldn't be found" instead of skipping it."""
    bad = {"type": "node", "id": True, "lat": s3_north(10), "lon": S3_LON,
           "tags": {"name": "Broken Id"}}
    fake_overpass([bad, s3_shop(1, "FreshWay", 1500)])
    r = s3_locate(prod_client, accuracy=5)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "couldn" not in body
    assert "FreshWay" in body


@pytest.mark.parametrize("name", ["​", "​⁠﻿", "\x00", "\x00\x01\x7f", "­"])
def test_s3_invisible_only_shop_name_is_skipped(prod_client, app, fake_overpass, name):
    """BUG: parse_store only rejects names that are blank after str.strip().
    A name made only of zero-width / control characters is listed (as an
    empty-looking button) but choosing it fails ("Please type the store's
    name.") because tidy_text strips it to nothing. Such shops are
    effectively unnamed and must be skipped like unnamed shops."""
    fake_overpass([s3_shop(5, name, 100), s3_shop(1, "FreshWay", 300)])
    r = s3_locate(prod_client)
    forms = s3_nearby_forms(r.get_data(as_text=True))
    assert [osm for _, osm in forms] == ["node/1"]


def test_s3_every_listed_store_can_be_chosen(prod_client, app, fake_overpass):
    """Whatever survives parsing must be choosable with the exact hidden fields."""
    weird = [
        s3_shop(1, "  Fresh\tWay  ", 100),
        s3_shop(2, "x" * 5000, 200, brand="y" * 5000, **{"addr:street": "z" * 5000}),
        s3_shop(3, "Café Market", 300),
        s3_shop(4, "🥦" * 200, 400),
        s3_shop(5, "Shop​Rite", 500),
        s3_shop(6, '"><script>alert(1)</script>', 600, brand="<b>", **{"addr:city": "'\"<>&"}),
    ]
    fake_overpass(weird)
    body = s3_locate(prod_client).get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body
    inputs = re.findall(r'<form hx-post="/stores/choose-nearby".*?</form>', body, flags=re.S)
    assert len(inputs) == 6
    for form in inputs:
        data = {htmllib.unescape(n): htmllib.unescape(v)
                for n, v in re.findall(r'name="([^"]+)" value="([^"]*)"', form)}
        data.pop("csrf_token", None)
        r = prod_client.post("/stores/choose-nearby", data=data, headers=HX)
        assert r.status_code == 200, data["osm_id"]
        assert r.headers.get("HX-Redirect") == "/trip", (data["osm_id"], r.get_data(as_text=True)[:300])
    assert Store.query.count() == 6
    assert all(len(s.name) <= 120 and len(s.address or "") <= 255 for s in Store.query.all())


def test_s3_junk_brand_tags_give_no_chain(app):
    for brand in [123, ["ShopRite"], {"x": 1}, "   ", "\t", True, None]:
        store = store_finder.parse_store(overpass_shop("node", 1, "A", 40.0, -74.0, brand=brand))
        assert store is not None and store["chain_name"] is None, brand


def test_s3_non_string_address_tags_not_shown_as_python_junk(app):
    """BUG (low): _format_address str()s every addr:* tag, so a list or dict
    tag value becomes "['Main St']" / "{'x': 1}" in the address shown to me
    and saved on the Store. Non-string tags should be ignored."""
    tags = {"addr:housenumber": ["12"], "addr:street": {"x": 1}, "addr:city": None}
    store = store_finder.parse_store(overpass_shop("node", 1, "A", 40.0, -74.0, **tags))
    assert store is not None
    assert store["address"] in (None, "")


def test_s3_5000_elements_does_not_crash(prod_client, app, fake_overpass):
    elements = [overpass_shop("node", i, f"Shop {i}", S3_LAT + (i % 70) * 0.0002,
                              S3_LON + (i // 70) * 0.0002) for i in range(1, 5001)]
    elements += elements[:500]  # duplicates too
    fake_overpass(elements)
    r = s3_locate(prod_client, accuracy=5)
    assert r.status_code == 200
    forms = s3_nearby_forms(r.get_data(as_text=True))
    assert len(forms) == 5000
    assert len({osm for _, osm in forms}) == 5000


# ---------------------------------------------------------------------------
# Stage 3: tampered /stores/choose-nearby
# ---------------------------------------------------------------------------


def _nearby_form(**overrides):
    data = {"osm_id": "node/123", "name": "FreshWay", "chain_name": "", "address": "",
            "latitude": "40.001", "longitude": "-74.0"}
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not None}


@pytest.mark.parametrize("osm_id", [None, "", "node/", "node", "/1", "1", "node/abc", "node/1.5",
                                    "node/-1", "NODE/1", "Node/1", "area/1", "way/1/2", " node/1",
                                    "node/ 1", "node/1 OR 1=1", "node/1'; DROP TABLE store;--",
                                    "node/" + "9" * 20, "x" * 10_000, "node/１２３", "node/١"])
def test_s3_choose_nearby_bad_osm_id_rejected(prod_client, app, osm_id):
    r = prod_client.post("/stores/choose-nearby", data=_nearby_form(osm_id=osm_id), headers=HX)
    assert r.status_code == 200
    assert "couldn" in r.get_data(as_text=True)
    assert r.headers.get("HX-Redirect") is None
    assert Store.query.count() == 0
    assert Trip.query.count() == 0
    assert_no_leak(r)


@pytest.mark.parametrize("variant", ["node/123\n", "node/0123", "node/000000000000000123"])
def test_s3_choose_nearby_osm_id_variants_do_not_duplicate_store(prod_client, app, variant):
    """BUG: OSM_ID_PATTERN (services.py) uses `$`, which also matches just
    before a trailing newline, and allows leading zeros. So "node/123\\n" and
    "node/0123" are accepted as different osm_ids from "node/123", creating a
    second Store row for the same OpenStreetMap shop (OSM id must be unique
    per physical location)."""
    prod_client.post("/stores/choose-nearby", data=_nearby_form(), headers=HX)
    prod_client.post("/stores/choose-nearby", data=_nearby_form(osm_id=variant), headers=HX)
    db.session.expire_all()
    assert Store.query.count() == 1
    assert Store.query.one().osm_id == "node/123"


@pytest.mark.parametrize("name", [None, "", "   ", "​", "\x00\x00", "n" * 121, "n" * 10_000])
def test_s3_choose_nearby_bad_name_rejected(prod_client, app, name):
    r = prod_client.post("/stores/choose-nearby", data=_nearby_form(name=name), headers=HX)
    assert r.status_code == 200
    assert r.headers.get("HX-Redirect") is None
    assert Store.query.count() == 0
    assert_no_leak(r)


@pytest.mark.parametrize("field,length", [("chain_name", 121), ("address", 256)])
def test_s3_choose_nearby_oversize_optional_fields_rejected(prod_client, app, field, length):
    r = prod_client.post("/stores/choose-nearby", data=_nearby_form(**{field: "a" * length}), headers=HX)
    assert r.headers.get("HX-Redirect") is None
    assert Store.query.count() == 0


@pytest.mark.parametrize("lat,lon", [(None, None), ("abc", "def"), ("nan", "nan"), ("inf", "-74"),
                                     ("91", "-74"), ("40", "181"), ("1e309", "0"), ("", "")])
def test_s3_choose_nearby_junk_coordinates_saved_as_unknown(prod_client, app, lat, lon):
    r = prod_client.post("/stores/choose-nearby", data=_nearby_form(latitude=lat, longitude=lon),
                         headers=HX)
    assert r.headers.get("HX-Redirect") == "/trip"
    store = Store.query.one()
    assert store.latitude is None and store.longitude is None


def test_s3_choose_nearby_payloads_escaped_on_trip(client, app):
    payload = '"><script>alert(1)</script>'
    client.post("/stores/choose-nearby", headers=HX,
                data=_nearby_form(name=payload, address=payload, chain_name=payload))
    for path in ("/trip", "/stores"):
        body = client.get(path).get_data(as_text=True)
        assert "<script>alert(1)</script>" not in body
    assert Store.query.one().name == payload


def test_s3_same_osm_store_chosen_twice_is_one_row(client, app):
    for name in ("FreshWay", "FreshWay Market", "FreshWay"):
        r = client.post("/stores/choose-nearby", data=_nearby_form(name=name), headers=HX)
        assert r.headers.get("HX-Redirect") == "/trip"
    assert Store.query.count() == 1
    assert Trip.query.count() == 1
    assert services.get_current_store().osm_id == "node/123"


def test_s3_race_same_osm_store_saved_concurrently(prod_client, app, inject_before_first_flush):
    """Another request saves the same OSM shop between our SELECT and INSERT."""
    def other_request(conn):
        conn.execute("INSERT INTO store (name, osm_id, is_favorite, created_at) "
                     "VALUES ('FreshWay', 'node/123', 0, '2026-01-01 00:00:00')")

    inject_before_first_flush(other_request)
    r = prod_client.post("/stores/choose-nearby", data=_nearby_form(), headers=HX)
    assert r.status_code == 200
    assert_no_leak(r)
    db.session.expire_all()
    assert Store.query.count() == 1


def test_s3_concurrent_choose_nearby_one_store_row(live_server, tmp_path):
    responses = _hammer(live_server, "/stores/choose-nearby", data=_nearby_form(), n=10)
    assert all(r.status_code < 500 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM store")[0][0] == 1
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status = 'active'")[0][0] == 1


# ---------------------------------------------------------------------------
# Stage 3: manual stores
# ---------------------------------------------------------------------------


def _manual(client, name, chain_name="", address=""):
    return client.post("/stores/manual", headers=HX,
                       data={"name": name, "chain_name": chain_name, "address": address})


@pytest.mark.parametrize("name,address", [
    ("corner shop", "1 main st"), (" CORNER  SHOP ", "1  MAIN ST "), ("Corner\tShop", "1\nMain St"),
    ("Corner Shop", " 1 Main St"),
])
def test_s3_manual_store_case_and_space_variants_reused(client, app, name, address):
    _manual(client, "Corner Shop", address="1 Main St")
    r = _manual(client, name, address=address)
    assert r.headers.get("HX-Redirect") == "/trip"
    assert Store.query.count() == 1


def test_s3_manual_store_different_address_is_new_location(client, app):
    _manual(client, "Corner Shop", address="1 Main St")
    _manual(client, "Corner Shop", address="99 Elm St")
    _manual(client, "Corner Shop")
    assert Store.query.count() == 3


def test_s3_manual_store_with_osm_store_of_same_name_is_separate(client, app):
    client.post("/stores/choose-nearby", data=_nearby_form(name="Corner Shop"), headers=HX)
    _manual(client, "Corner Shop")
    _manual(client, "corner shop")
    assert Store.query.count() == 2


@pytest.mark.parametrize("name", [None, "", "   ", "\t\n", "​​", "\x00", "n" * 121])
def test_s3_manual_store_bad_name_rejected_and_form_kept(prod_client, app, name):
    data = {"chain_name": "Kept Chain", "address": "Kept Address"}
    if name is not None:
        data["name"] = name
    r = prod_client.post("/stores/manual", data=data, headers=HX)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert r.headers.get("HX-Redirect") is None
    assert 'role="alert"' in body
    assert 'value="Kept Address"' in body and 'value="Kept Chain"' in body
    assert Store.query.count() == 0 and Trip.query.count() == 0
    assert_no_leak(r)


def test_s3_manual_store_length_limits(client, app):
    assert _manual(client, "n" * 120).headers.get("HX-Redirect") == "/trip"
    assert _manual(client, "a", chain_name="c" * 121).headers.get("HX-Redirect") is None
    assert _manual(client, "b", address="d" * 256).headers.get("HX-Redirect") is None
    assert _manual(client, "c", address="d" * 255).headers.get("HX-Redirect") == "/trip"
    assert Store.query.count() == 2


def test_s3_manual_store_payloads_escaped_including_refilled_form(client, app):
    payload = '"><script>alert(1)</script>'
    r = _manual(client, payload + "x" * 200, chain_name=payload, address=payload)  # too long
    body = r.get_data(as_text=True)
    assert "<script>alert(1)</script>" not in body
    _manual(client, payload, chain_name=payload, address=payload)
    for path in ("/trip", "/stores"):
        assert "<script>alert(1)</script>" not in client.get(path).get_data(as_text=True)


def test_s3_manual_store_without_htmx_redirects(client, app):
    r = client.post("/stores/manual", data={"name": ""})
    assert r.status_code == 302 and r.headers["Location"].endswith("/stores")
    r = client.post("/stores/manual", data={"name": "Corner Shop"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/trip")


def test_s3_manual_chain_key_normalized(client, app):
    for chain in ("ShopRite", "Shoprite", "Shop-Rite", " SHOP-RITE "):
        _manual(client, f"Store {chain}", chain_name=chain)
    assert {s.chain_key for s in Store.query.all()} == {"shoprite"}


# ---------------------------------------------------------------------------
# Stage 3: choosing / switching stores, trips and purchase history
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_id", ["0", "999", "99999999999999999999", "9223372036854775808"])
def test_s3_choose_missing_store_friendly_and_no_trip(prod_client, app, store_id):
    r = prod_client.post(f"/stores/{store_id}/choose", headers=HX)
    assert r.status_code == 200
    assert "no longer exists" in r.get_data(as_text=True)
    assert Trip.query.count() == 0
    assert_no_leak(r)


@pytest.mark.parametrize("path", ["/stores/-1/choose", "/stores/abc/choose", "/stores/1.5/favorite",
                                  "/stores//choose"])
def test_s3_non_numeric_store_ids_404(prod_client, app, path):
    r = prod_client.post(path, headers=HX)
    assert r.status_code == 404
    assert_no_leak(r)


def test_s3_switching_stores_mid_trip_keeps_items_and_history(client, app):
    a, b = s3_new_store("Store A"), s3_new_store("Store B")
    ids = [s3_trip_item(n) for n in ("Milk", "Eggs", "Bread", "Rice")]

    client.post(f"/stores/{a.id}/choose", headers=HX)
    client.post(f"/trip-items/{ids[0]}/check", headers=HX)
    for _ in range(5):  # flip back and forth
        client.post(f"/stores/{b.id}/choose", headers=HX)
        client.post(f"/stores/{a.id}/choose", headers=HX)
    client.post(f"/stores/{b.id}/choose", headers=HX)
    client.post(f"/trip-items/{ids[1]}/check", headers=HX)
    # Undo and redo the first item at the new store: it's a new purchase there.
    client.post(f"/trip-items/{ids[0]}/undo", headers=HX)
    client.post(f"/trip-items/{ids[0]}/check", headers=HX)
    client.post(f"/stores/{a.id}/choose", headers=HX)
    client.post(f"/trip-items/{ids[2]}/check", headers=HX)

    db.session.expire_all()
    by_item = {p.trip_item_id: p.store_id for p in PurchaseHistory.query.all()}
    assert by_item == {ids[0]: b.id, ids[1]: b.id, ids[2]: a.id}
    assert TripItem.query.count() == 4
    assert Trip.query.count() == 1
    assert Trip.query.one().store_id == a.id
    body = client.get("/trip").get_data(as_text=True)
    assert all(n in body for n in ("Milk", "Eggs", "Bread", "Rice"))


def test_s3_history_survives_osm_store_rename(client, app):
    """Re-saving an OSM store with a new name must not rewrite purchase links."""
    client.post("/stores/choose-nearby", data=_nearby_form(name="Old Name"), headers=HX)
    tid = s3_trip_item("Milk")
    client.post(f"/trip-items/{tid}/check", headers=HX)
    client.post("/stores/choose-nearby", data=_nearby_form(name="New Name"), headers=HX)
    store = Store.query.one()
    assert PurchaseHistory.query.one().store_id == store.id


def test_s3_finish_trip_then_choose_store_starts_new_trip(client, app):
    a, b = s3_new_store("Store A"), s3_new_store("Store B")
    ids = [s3_trip_item(n) for n in ("Milk", "Eggs")]
    client.post(f"/stores/{a.id}/choose", headers=HX)
    client.post(f"/trip-items/{ids[0]}/check", headers=HX)
    old_trip = Trip.query.one()
    client.post(f"/trips/{old_trip.id}/finish", data={"carry_over": "1"}, headers=HX)
    client.post(f"/stores/{b.id}/choose", headers=HX)
    db.session.expire_all()
    assert Trip.query.filter_by(status="active").count() == 1
    active = services.get_active_trip()
    assert active.id != old_trip.id and active.store_id == b.id
    assert db.session.get(Trip, old_trip.id).store_id == a.id
    assert PurchaseHistory.query.one().store_id == a.id
    # Choosing again (double tap) doesn't create another trip.
    client.post(f"/stores/{b.id}/choose", headers=HX)
    assert Trip.query.filter_by(status="active").count() == 1


def test_s3_choosing_finished_trips_store_with_no_active_trip(client, app):
    a = s3_new_store("Store A")
    tid = s3_trip_item("Milk")
    client.post(f"/stores/{a.id}/choose", headers=HX)
    client.post(f"/trip-items/{tid}/check", headers=HX)
    trip = Trip.query.one()
    client.post(f"/trips/{trip.id}/finish", headers=HX)
    assert services.get_active_trip() is None or services.get_active_trip().id != trip.id
    r = client.post(f"/stores/{a.id}/choose", headers=HX)
    assert r.headers.get("HX-Redirect") == "/trip"
    assert services.get_current_store().id == a.id
    assert Trip.query.filter_by(status="active").count() == 1


def test_s3_concurrent_choose_store_one_active_trip(live_server, tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.execute("INSERT INTO store (name, is_favorite, created_at) VALUES ('A', 0, '2026-01-01')")
    conn.commit()
    conn.close()
    responses = _hammer(live_server, "/stores/1/choose", n=10)
    assert all(r.status_code < 500 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status = 'active'")[0][0] == 1


# ---------------------------------------------------------------------------
# Stage 3: favorites, recent, the picker
# ---------------------------------------------------------------------------


def test_s3_favorite_toggle_twice_and_htmx_partial(client, app):
    a = s3_new_store("Store A", is_favorite=False, last_visited_at=services.utc_now())
    r = client.post(f"/stores/{a.id}/favorite", headers=HX)
    assert r.headers.get("HX-Retarget") == "#saved-stores"
    assert 'aria-pressed="true"' in r.get_data(as_text=True)
    client.post(f"/stores/{a.id}/favorite", headers=HX)
    db.session.expire_all()
    assert db.session.get(Store, a.id).is_favorite is False


@pytest.mark.parametrize("store_id", ["0", "999", "99999999999999999999"])
def test_s3_favorite_missing_store_friendly(prod_client, app, store_id):
    r = prod_client.post(f"/stores/{store_id}/favorite", headers=HX)
    assert r.status_code == 200
    assert "no longer exists" in r.get_data(as_text=True)
    assert_no_leak(r)


def test_s3_concurrent_favorite_toggles_never_500(live_server, tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.execute("INSERT INTO store (name, is_favorite, created_at) VALUES ('A', 0, '2026-01-01')")
    conn.commit()
    conn.close()
    responses = _hammer(live_server, "/stores/1/favorite", n=10)
    assert all(r.status_code < 500 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM store")[0][0] == 1
    assert _sql(tmp_path, "SELECT is_favorite FROM store")[0][0] in (0, 1)


def test_s3_picker_never_lists_a_store_twice(client, app, fake_overpass):
    # node/1 is a favorite AND recently visited; node/2 is recent; node/3..8
    # are older recents (only 5 recent are shown); node/9 is new.
    now = services.utc_now()
    from datetime import timedelta
    s3_new_store("Fav", osm_id="node/1", is_favorite=True, last_visited_at=now)
    s3_new_store("Recent", osm_id="node/2", last_visited_at=now - timedelta(minutes=1))
    for i in range(3, 9):
        s3_new_store(f"Old {i}", osm_id=f"node/{i}", last_visited_at=now - timedelta(days=i))
    fake_overpass([s3_shop(i, name, 100 * i) for i, name in
                   [(1, "Fav"), (2, "Recent"), (3, "Old 3"), (8, "Old 8"), (9, "New")]])
    page = client.get("/stores").get_data(as_text=True)
    near = s3_locate(client).get_data(as_text=True)
    saved_ids = re.findall(r'hx-post="/stores/(\d+)/choose"', page)
    near_forms = s3_nearby_forms(near)
    near_ids = [re.search(r"/stores/(\d+)/choose", a).group(1) for a, osm in near_forms if osm is None]
    assert len(saved_ids) == len(set(saved_ids)) == 6  # 1 favorite + 5 recent
    assert not set(saved_ids) & set(near_ids)
    # Old 8 is not in Recent (6th oldest), so it is listed nearby, by id.
    old8 = Store.query.filter_by(osm_id="node/8").one()
    assert str(old8.id) in near_ids
    assert [osm for _, osm in near_forms if osm] == ["node/9"]
    assert Store.query.count() == 8


def test_s3_refreshing_picker_changes_nothing_and_never_searches(client, app, fake_overpass):
    calls = fake_overpass([s3_shop(1, "FreshWay", 10)])
    s3_new_store("A", last_visited_at=services.utc_now())
    before = (Store.query.count(), Trip.query.count())
    for path in ("/stores", "/stores?locate=1", f"/stores?latitude={S3_LAT}&longitude={S3_LON}",
                 "/stores?locate=1&accuracy=1"):
        for _ in range(3):
            r = client.get(path)
            assert r.status_code == 200
    assert calls == []
    assert (Store.query.count(), Trip.query.count()) == before


def test_s3_current_store_marked_and_change_link_on_trip(client, app):
    a = s3_new_store("Store A")
    client.post(f"/stores/{a.id}/choose", headers=HX)
    assert "✓ Current" in client.get("/stores").get_data(as_text=True)
    trip = client.get("/trip").get_data(as_text=True)
    assert "Store A" in trip and 'href="/stores"' in trip


# ---------------------------------------------------------------------------
# Stage 3: cache and privacy
# ---------------------------------------------------------------------------


def test_s3_cache_reused_for_nearby_coordinates_and_resorted(app, fake_overpass):
    calls = fake_overpass([overpass_shop("node", 1, "West", 40.0001, -74.0020),
                           overpass_shop("node", 2, "East", 40.0001, -73.9985)])
    west = store_finder.find_nearby_stores(40.0001, -74.0004, now=0)
    east = store_finder.find_nearby_stores(40.0002, -73.9996, now=1)  # same ~110 m bucket
    assert len(calls) == 1
    assert [s["name"] for s in west] == ["West", "East"]
    assert [s["name"] for s in east] == ["East", "West"]


def test_s3_cache_not_used_for_other_coordinates_or_after_expiry(app, fake_overpass):
    calls = fake_overpass([])
    store_finder.find_nearby_stores(40.0, -74.0, now=0)
    store_finder.find_nearby_stores(40.01, -74.0, now=1)
    assert len(calls) == 2
    store_finder.find_nearby_stores(40.0, -74.0, now=599)
    assert len(calls) == 2
    store_finder.find_nearby_stores(40.0, -74.0, now=601)
    assert len(calls) == 3


def test_s3_cache_bounded_and_rounded_only(app, fake_overpass):
    fake_overpass([])
    for i in range(200):
        store_finder.find_nearby_stores(40.123456789 + i * 0.01, -74.987654321, now=i)
    assert len(store_finder._cache) <= store_finder.CACHE_MAX_ENTRIES
    for lat, lon in store_finder._cache:
        assert round(lat, 3) == lat and round(lon, 3) == lon
    assert "987654" not in repr(store_finder._cache)


def test_s3_cache_results_not_mutated_by_callers(app, fake_overpass):
    fake_overpass([s3_shop(1, "FreshWay", 300)])
    first = store_finder.find_nearby_stores(S3_LAT, S3_LON, now=0)
    first[0]["name"] = "HACKED"
    first.clear()
    again = store_finder.find_nearby_stores(S3_LAT, S3_LON, now=1)
    assert [s["name"] for s in again] == ["FreshWay"]


def test_s3_my_coordinates_never_saved_or_echoed(client, app, fake_overpass, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    my_lat, my_lon = "40.0000123456", "-74.0000654321"
    fake_overpass([s3_shop(1, "FreshWay", 20), s3_shop(2, "Far Mart", 900)])
    responses = [s3_locate(client, my_lat, my_lon, accuracy="3")]          # auto-picks
    store_finder.clear_cache()
    responses.append(s3_locate(client, my_lat, my_lon))                     # list
    responses.append(client.post("/stores/nearby", data={"problem": "denied"}, headers=HX))
    responses += [client.get("/trip"), client.get("/stores")]
    assert s3_auto_picked(responses[0])
    for r in responses:
        blob = r.get_data(as_text=True) + repr(dict(r.headers))
        assert "123456" not in blob and "654321" not in blob
    assert "123456" not in caplog.text and "654321" not in caplog.text
    db.session.commit()
    raw = open(db_file(), "rb").read()
    assert b"123456" not in raw and b"654321" not in raw
    conn = sqlite3.connect(db_file())
    try:
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            for row in conn.execute(f"SELECT * FROM {table}"):
                assert "123456" not in repr(row) and "654321" not in repr(row)
    finally:
        conn.close()
    store = Store.query.filter_by(osm_id="node/1").one()
    assert store.latitude == pytest.approx(s3_north(20)) and store.longitude == S3_LON


def test_s3_location_js_posts_body_not_url():
    import os
    src = open(os.path.join(os.path.dirname(store_finder.__file__), "static", "js", "location.js")).read()
    assert 'htmx.ajax("POST"' in src
    assert "?latitude" not in src and "location.href" not in src
    assert "isSecureContext" in src and '"geolocation" in navigator' in src
    assert "PERMISSION_DENIED" in src and "TIMEOUT" in src


# ---------------------------------------------------------------------------
# Stage 3: CSRF on every new POST
# ---------------------------------------------------------------------------


S3_POSTS = ["/stores/nearby", "/stores/1/choose", "/stores/choose-nearby", "/stores/manual",
            "/stores/1/favorite"]


@pytest.mark.parametrize("path", S3_POSTS)
@pytest.mark.parametrize("token", [None, "bogus", ""])
def test_s3_csrf_required_on_store_posts(csrf_app, fake_overpass, path, token):
    calls = fake_overpass([s3_shop(1, "FreshWay", 10)])
    client = csrf_app.test_client()
    s3_new_store("A")
    data = {**_nearby_form(), "latitude": S3_LAT, "longitude": S3_LON, "accuracy": "5"}
    headers = dict(HX)
    if token is not None:
        headers["X-CSRFToken"] = token
    r = client.post(path, data=data, headers=headers)
    assert r.status_code == 400
    assert calls == []
    db.session.expire_all()
    assert Store.query.count() == 1 and Trip.query.count() == 0
    assert Store.query.one().is_favorite is False
    assert_no_leak(r)


def test_s3_csrf_token_from_other_session_rejected(csrf_app, fake_overpass):
    fake_overpass([])
    a, b = csrf_app.test_client(), csrf_app.test_client()
    token = _csrf_token(a)
    _csrf_token(b)
    r = b.post("/stores/manual", data={"name": "X"}, headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 400
    assert Store.query.count() == 0


@pytest.mark.parametrize("path", S3_POSTS)
def test_s3_store_posts_work_with_valid_token(csrf_app, fake_overpass, path):
    fake_overpass([s3_shop(1, "FreshWay", 300)])
    client = csrf_app.test_client()
    s3_new_store("A")
    token = _csrf_token(client)
    data = {**_nearby_form(), "latitude": S3_LAT, "longitude": S3_LON}
    r = client.post(path, data=data, headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 200


# ===========================================================================
# ===========================================================================
# STAGE 4 BREAKER TESTS
# Aisle learning: guess_category, the aisle picker (GET/POST
# /trip-items/<id>/aisle), check-off prompt, AisleMapping per store, chain
# estimates, SectionOrder learning in finish_trip, Trip sorting by location.
# Failing tests here are regression tests for real bugs (correct behaviour
# is asserted). Temp DBs only; the network is never called.
# ===========================================================================
# ===========================================================================

import os  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

import markupsafe  # noqa: E402

from models import SectionOrder  # noqa: E402

S4_T0 = datetime(2026, 6, 1, 12, 0, 0)


def s4_store(name="FreshWay Market", chain=None, address=None):
    store = Store(name=name, chain_name=chain, chain_key=services.normalize_chain_name(chain),
                  address=address)
    db.session.add(store)
    db.session.commit()
    return store


def s4_shop_at(store):
    """Set the active trip's store (None = no store). Returns the trip."""
    trip = services.get_or_create_active_trip()
    trip.store_id = store.id if store is not None else None
    db.session.commit()
    return trip


def s4_ti(name, category="Other"):
    """A staple on the active trip; returns (trip_item_id, item_id)."""
    item = staple(name, category)
    trip = services.get_or_create_active_trip()
    db.session.commit()
    ti = TripItem(trip_id=trip.id, item_id=item.id)
    db.session.add(ti)
    db.session.commit()
    return ti.id, item.id


def s4_map(store, item_id, aisle=None, label=None, when=S4_T0):
    db.session.add(AisleMapping(store_id=store.id, item_id=item_id, aisle_number=aisle,
                                section_label=label, updated_at=when))
    db.session.commit()


def s4_save(client, ti_id, headers=HX, **data):
    return client.post(f"/trip-items/{ti_id}/aisle", data=data, headers=headers)


def s4_check(client, ti_id, headers=HX):
    return client.post(f"/trip-items/{ti_id}/check", headers=headers)


def s4_mappings(**filters):
    db.session.expire_all()
    return [(m.store_id, m.item_id, m.aisle_number, m.section_label)
            for m in AisleMapping.query.filter_by(**filters).order_by(AisleMapping.id)]


def s4_orders(store_id):
    db.session.expire_all()
    return {o.section_label: (o.walking_position, o.observations)
            for o in SectionOrder.query.filter_by(store_id=store_id)}


# Corrected after the MVP scope change: several Stage 4 tests below checked
# that finishing a trip saved averaged section positions (s4_orders). That
# rule was replaced, as approved, by learning from pairs of places in past
# trips (route_order.py), and trips no longer write SectionOrder at all.
# Those tests now check what the new method learns from instead:
# s4_routes = one list of places per finished trip at the store.
def s4_routes(store_id):
    db.session.expire_all()
    return services.past_routes_at(store_id)


def s4_headers(body):
    """[(label, count, by_category)] for each to-buy group header, in page order."""
    return [(htmllib.unescape(m.group(1)).strip(), int(m.group(2)), bool(m.group(3)))
            for m in re.finditer(r'<h2 class="sticky[^"]*">\s*(.*?)\s*<span[^>]*>· (\d+)'
                                 r'( · by category)?</span>', body, re.S)]


def s4_picker_open(body):
    return 'id="aisle-picker"' in body


# ---------------------------------------------------------------------------
# Stage 4: category guessing with tricky names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name, category", [
    # Plurals of keywords must match (spec: "simple plurals match").
    ("Bananas", "Produce"), ("Cherries", "Produce"), ("Tomatoes", "Produce"),
    ("Peaches", "Produce"), ("Strawberries", "Produce"), ("Mangoes", "Produce"),
    ("Toothbrushes", "Personal Care"), ("Batteries", "Household"), ("Candies", "Snacks"),
    ("Eggs", "Dairy"), ("Buns", "Bakery"), ("Teas", "Drinks"), ("Couscous", "Pantry"),
    ("Cookies", "Snacks"),          # BUG: "cookies" -> "cooky", never matches "cookie"
    ("Oreo Cookies", "Snacks"),     # BUG: same
    ("Brioches", "Bakery"),         # BUG: "brioches" -> "brioch", never matches "brioche"
])
def test_s4_plural_keywords_match(name, category):
    assert services.guess_category(name) == category


@pytest.mark.parametrize("name, category", [
    ("Pineapple", "Produce"), ("Grapefruit", "Other"), ("Scallion", "Produce"),
    ("Rice", "Pantry"), ("Iced tea", "Drinks"), ("Unfrozen peas", "Other"),
    ("Frozenyogurt", "Other"), ("Frozen-pizza", "Frozen"), ("frozen spinach", "Frozen"),
    ("Canned tomatoes", "Pantry"), ("milk/eggs", "Dairy"), ("Chips&Salsa", "Snacks"),
    ("Chocolate milk", "Dairy"), ("Milk chocolate", "Snacks"), ("Peanut butter", "Pantry"),
    ("ICE CREAM", "Frozen"), ("ＭＩＬＫ", "Dairy"), ("🥛milk🥛", "Dairy"), ("M​ilk", "Dairy"),
    ("🍎", "Other"), ("牛奶", "Other"), ("חלב", "Other"), ("‮klim", "Other"),
    ("ﬁsh", "Meat"), ("Straße salt", "Pantry"), ("2% milk", "Dairy"), ("milk2go", "Dairy"),
    ("apple banana milk bread rice", "Pantry"), ("peanut butter milk", "Pantry"),
    ("", "Other"), ("   ", "Other"), ("!!!", "Other"),
])
def test_s4_tricky_names_guess_predictably(name, category):
    assert services.guess_category(name) == category


def test_s4_100_char_keyword_soup_is_deterministic_and_fast(client, app):
    words = [k for keywords in services.CATEGORY_KEYWORDS.values() for k in keywords if " " not in k]
    name = " ".join(words)[:100].rsplit(" ", 1)[0]
    started = time.perf_counter()
    results = {services.guess_category(name) for _ in range(50)}
    assert time.perf_counter() - started < 5
    assert len(results) == 1
    r = add(client, name)
    assert r.status_code == 200
    item = Item.query.one()
    assert item.category == results.pop()


def test_s4_new_items_via_route_get_guess_existing_never_recategorized(client, app):
    staple("Milk", "Household")
    add(client, "  MILK ", page="trip")
    add(client, "Oreo Cookies", kind="once", page="trip")
    db.session.expire_all()
    assert Item.query.filter_by(normalized_name="milk").one().category == "Household"
    # BUG (plural "cookies" never matches "cookie"): saved as "Other".
    assert Item.query.filter_by(normalized_name="oreo cookies").one().category == "Snacks"


# ---------------------------------------------------------------------------
# Stage 4: aisle picker input
# ---------------------------------------------------------------------------


@pytest.fixture
def s4_one(app):
    """An independent store, shopping there, with Milk on the trip."""
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    ti_id, item_id = s4_ti("Milk", "Dairy")
    return store, ti_id, item_id


@pytest.mark.parametrize("raw, expected", [
    ("1", 1), ("200", 200), (" 5 ", 5), ("007", 7), ("30", 30), ("31", 31),
])
def test_s4_aisle_number_accepted(client, s4_one, raw, expected):
    store, ti_id, item_id = s4_one
    r = s4_save(client, ti_id, aisle_number=raw)
    assert r.status_code == 200
    assert s4_mappings() == [(store.id, item_id, expected, None)]
    assert f"Aisle {expected}" in r.get_data(as_text=True)


@pytest.mark.parametrize("raw", [
    "0", "-1", "201", "1e3", "5.0", "1" + "0" * 30, " ", "abc", "0x10", "NaN", "inf",
    "5 5", "\x00", "9" * 5000, "١" * 5000,
    "5_0", "1_0_0",  # BUG: int() accepts underscores, so these save Aisle 50 / Aisle 100
])
def test_s4_aisle_number_junk_rejected(prod_client, s4_one, raw):
    store, ti_id, item_id = s4_one
    r = s4_save(prod_client, ti_id, aisle_number=raw)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert_no_leak(r)
    assert "⚠️" in body and s4_picker_open(body)
    assert s4_mappings() == []


def test_s4_empty_form_and_missing_fields_rejected(prod_client, s4_one):
    store, ti_id, item_id = s4_one
    for data in ({}, {"aisle_number": ""}, {"section_label": ""}, {"typed_location": ""},
                 {"aisle_number": "", "section_label": "", "typed_location": "   "}):
        r = s4_save(prod_client, ti_id, **data)
        assert r.status_code == 200
        assert "Please choose an aisle or a section." in r.get_data(as_text=True)
    assert s4_mappings() == []


def test_s4_aisle_and_section_both_sent_saves_exactly_one_location(client, s4_one):
    store, ti_id, item_id = s4_one
    r = s4_save(client, ti_id, aisle_number="4", section_label="Deli")
    assert r.status_code == 200
    rows = s4_mappings()
    assert len(rows) == 1
    assert (rows[0][2] is None) != (rows[0][3] is None)


@pytest.mark.parametrize("typed, expected", [
    ("aisle 0042", 42), ("AISLE 42", 42), ("Aisle42", 42), ("  42  ", 42),
    ("aisle 42", 42), ("42​", 42), ("Aisle  \t 7", 7), ("200", 200),
])
def test_s4_typed_aisle_numbers(client, s4_one, typed, expected):
    store, ti_id, item_id = s4_one
    r = s4_save(client, ti_id, typed_location=typed)
    assert r.status_code == 200
    assert s4_mappings() == [(store.id, item_id, expected, None)]


@pytest.mark.parametrize("typed", [
    "0", "aisle 0", "201", "aisle 999", "Aisle 0000",
    # BUG: these junk numbers are silently saved as SECTIONS named "12345", "-1", ...
    "12345", "aisle 12345", "-1", "aisle -1", "Aisle -3",
])
def test_s4_typed_junk_aisle_numbers_rejected(prod_client, s4_one, typed):
    store, ti_id, item_id = s4_one
    r = s4_save(prod_client, ti_id, typed_location=typed)
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert_no_leak(r)
    assert "⚠️" in body and s4_picker_open(body)
    assert s4_mappings() == []


@pytest.mark.parametrize("typed", ["４２", "ａｉｓｌｅ ４２", "Aisle ４２"])
def test_s4_typed_fullwidth_digits_are_an_aisle_not_a_section(client, s4_one, typed):
    """BUG: the aisle_number field accepts "５" (int() reads it), but typed
    full-width digits (common with CJK keyboards) are saved as a SECTION
    called "４２", which sorts after every aisle and every category."""
    store, ti_id, item_id = s4_one
    s4_save(client, ti_id, typed_location=typed)
    assert s4_mappings() in ([], [(store.id, item_id, 42, None)])


@pytest.mark.parametrize("label", ["​", "⁠", "﻿", "­", "​ ‍",
                                   "‮", "\t\n", "   "])
def test_s4_invisible_or_blank_section_label_rejected(client, s4_one, label):
    store, ti_id, item_id = s4_one
    for field in ("section_label", "typed_location"):
        r = s4_save(client, ti_id, **{field: label})
        assert "⚠️" in r.get_data(as_text=True)
    assert s4_mappings() == []


def test_s4_section_label_length_limit_and_typed_text_kept(client, s4_one):
    store, ti_id, item_id = s4_one
    too_long = "<b>" + "x" * 38  # 41 characters
    r = s4_save(client, ti_id, typed_location=too_long)
    body = r.get_data(as_text=True)
    assert "too long" in body and s4_picker_open(body)
    assert 'value="&lt;b&gt;' + "x" * 38 + '"' in body
    assert "<b>xxx" not in body
    r = s4_save(client, ti_id, section_label="y" * 41)
    assert "too long" in r.get_data(as_text=True)
    assert s4_mappings() == []
    # 40 after trimming / collapsing is fine.
    s4_save(client, ti_id, typed_location="  " + "z" * 20 + "   " + "z" * 19 + "  ")
    assert s4_mappings() == [(store.id, item_id, None, "z" * 20 + " " + "z" * 19)]


@pytest.mark.parametrize("label", ["🥛 Dairy cooler", "Back wall 👨‍👩‍👧", "冷蔵コーナー", "قسم الألبان",
                                   "Straße", "Aisle 5B"])
def test_s4_unicode_section_labels_round_trip(client, s4_one, label):
    store, ti_id, item_id = s4_one
    r = s4_save(client, ti_id, typed_location=label)
    assert r.status_code == 200
    assert s4_mappings() == [(store.id, item_id, None, label)]
    body = trip_body(client)
    assert label in body


S4_PAYLOADS = ['<script>alert(1)</script>', '"><img src=x onerror=alert(1)>',
               "' onmouseover='alert(1)", "{{7*7}}", "</h2><script>x()</script>"]


@pytest.mark.parametrize("payload", S4_PAYLOADS)
def test_s4_section_label_xss_escaped_in_headers_chips_and_messages(client, app, payload):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    milk_ti, _ = s4_ti("Milk", "Dairy")
    eggs_ti, _ = s4_ti("Eggs", "Dairy")
    r = s4_save(client, milk_ti, typed_location=payload)
    bodies = [r.get_data(as_text=True)]                       # message
    bodies.append(trip_body(client))                           # group header
    bodies.append(client.get(f"/trip-items/{eggs_ti}/aisle", headers=HX).get_data(as_text=True))
    bodies.append(client.get(f"/trip-items/{eggs_ti}/aisle").get_data(as_text=True))  # full page
    bodies.append(s4_save(client, eggs_ti, typed_location=payload + "z" * 41)
                  .get_data(as_text=True))                     # error + refilled input
    for body in bodies:
        assert payload not in body or payload == "{{7*7}}"
        assert "<script>alert(1)" not in body and "<img src=x" not in body
    assert "Used here before" in bodies[2]
    assert any(str(markupsafe.escape(payload)) in b for b in bodies)
    if payload == "{{7*7}}":
        assert all(">49<" not in b for b in bodies)


def test_s4_case_variant_labels_share_spelling_group_and_section_order(client, app):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    tis = [s4_ti(name, "Other")[0] for name in ("A1", "B1", "C1", "D1")]
    s4_save(client, tis[0], typed_location="Back wall")
    s4_save(client, tis[1], section_label="BACK WALL")
    s4_save(client, tis[2], typed_location="  back   WALL ")
    s4_save(client, tis[3], section_label="Back Wall")
    assert {row[3] for row in s4_mappings()} == {"Back wall"}
    picker = client.get(f"/trip-items/{tis[3]}/aisle", headers=HX).get_data(as_text=True)
    assert picker.count('value="Back wall"') == 1
    assert s4_headers(trip_body(client)) == [("Back wall", 4, False)]
    for ti in tis[:3]:
        s4_check(client, ti)
    trip = Trip.query.filter_by(status="active").one()
    client.post(f"/trips/{trip.id}/finish", headers=HX)
    # One spelling, one place: the three check-offs are the same section.
    assert s4_routes(store.id) == [[("section", "back wall")] * 3]
    assert services.walking_route(store).count(("section", "back wall")) == 1


def test_s4_clear_with_nothing_saved_and_clear_only_this_store(client, app):
    a = s4_store("FreshWay Market", "FreshWay", "1 A St")
    b = s4_store("FreshWay Market", "FreshWay", "2 B St")
    ti_id, item_id = s4_ti("Milk", "Dairy")
    s4_map(a, item_id, aisle=12)
    s4_shop_at(b)
    r = s4_save(client, ti_id, clear="1")
    assert r.status_code == 200
    assert s4_mappings() == [(a.id, item_id, 12, None)]
    s4_save(client, ti_id, aisle_number="3")
    s4_save(client, ti_id, clear="1", aisle_number="9")
    assert s4_mappings() == [(a.id, item_id, 12, None)]


# ---------------------------------------------------------------------------
# Stage 4: tampered ids, no store, deleted store, switching stores
# ---------------------------------------------------------------------------


def _s4_finished_trip_item(store):
    """A trip item on a FINISHED trip at `store`; returns its id."""
    s4_shop_at(store)
    ti_id, _ = s4_ti("Old thing")
    trip = Trip.query.filter_by(status="active").one()
    services.finish_trip(trip.id, carry_over_unchecked=False)
    return ti_id


@pytest.mark.parametrize("which", ["finished", "missing", "zero", "huge", "huger", "minus"])
@pytest.mark.parametrize("htmx", [True, False])
def test_s4_tampered_trip_item_ids_friendly(prod_client, app, which, htmx):
    store = s4_store("Corner Shop")
    finished_id = _s4_finished_trip_item(store)
    s4_shop_at(store)
    s4_ti("Milk")
    ti_id = {"finished": finished_id, "missing": 9999, "zero": 0, "huge": 2**63,
             "huger": 2**70, "minus": -1}[which]
    headers = HX if htmx else {}
    responses = [prod_client.get(f"/trip-items/{ti_id}/aisle", headers=headers),
                 s4_save(prod_client, ti_id, headers=headers, aisle_number="5"),
                 s4_save(prod_client, ti_id, headers=headers, clear="1"),
                 s4_save(prod_client, ti_id, headers=headers, typed_location="x" * 99)]
    for r in responses:
        assert r.status_code in (200, 302, 404)
        assert_no_leak(r)
    assert s4_mappings() == []


def test_s4_no_store_no_prompt_no_save(prod_client, app):
    s4_shop_at(None)
    ti_id, _ = s4_ti("Milk")
    body = s4_check(prod_client, ti_id).get_data(as_text=True)
    assert not s4_picker_open(body)
    for r in (prod_client.get(f"/trip-items/{ti_id}/aisle", headers=HX),
              s4_save(prod_client, ti_id, aisle_number="5"),
              s4_save(prod_client, ti_id, aisle_number="5", headers={})):
        assert r.status_code in (200, 302)
        assert_no_leak(r)
    assert s4_mappings() == []


def test_s4_store_deleted_mid_trip(prod_client, app):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    ti_id, item_id = s4_ti("Milk")
    other_ti, _ = s4_ti("Eggs")
    s4_save(prod_client, ti_id, aisle_number="5")
    db.session.execute(db.text("DELETE FROM store WHERE id = :i"), {"i": store.id})
    db.session.commit()
    db.session.expire_all()
    assert s4_mappings() == []  # CASCADE
    for r in (prod_client.get("/trip"), s4_check(prod_client, other_ti),
              prod_client.get(f"/trip-items/{ti_id}/aisle", headers=HX),
              s4_save(prod_client, ti_id, aisle_number="6")):
        assert r.status_code == 200
        assert_no_leak(r)
    assert s4_mappings() == []


def test_s4_bought_item_maps_to_store_where_checked_off(client, app):
    a = s4_store("Store A", "FreshWay", "1 A St")
    b = s4_store("Store B", "FreshWay", "2 B St")
    s4_shop_at(a)
    milk_ti, milk = s4_ti("Milk", "Dairy")
    eggs_ti, eggs = s4_ti("Eggs", "Dairy")
    body = s4_check(client, milk_ti).get_data(as_text=True)
    assert s4_picker_open(body) and "At Store A" in body
    client.post(f"/stores/{b.id}/choose", headers=HX)
    picker = client.get(f"/trip-items/{milk_ti}/aisle", headers=HX).get_data(as_text=True)
    assert "At Store A" in picker
    s4_save(client, milk_ti, aisle_number="12")
    s4_save(client, eggs_ti, aisle_number="3")
    assert s4_mappings(item_id=milk) == [(a.id, milk, 12, None)]
    assert s4_mappings(item_id=eggs) == [(b.id, eggs, 3, None)]
    s4_save(client, milk_ti, clear="1")
    assert s4_mappings(item_id=milk) == []


@pytest.mark.parametrize("how", ["checked_off_without_store", "purchase_store_deleted"])
def test_s4_bought_item_with_no_purchase_store_not_saved_at_current_store(prod_client, app, how):
    """BUG: store_for_aisles() falls back to the trip's CURRENT store when a bought
    item's purchase has no store. Checked off before a store was chosen (or at a
    store that was since deleted), then shopping at C: GET/POST
    /trip-items/<id>/aisle saves the location at C, where it was never bought.
    Spec: a bought item's location is saved for the store where it was checked off
    (and 📍 is only offered on bought rows when the purchase had a store)."""
    c = s4_store("Store C")
    if how == "checked_off_without_store":
        s4_shop_at(None)
        ti_id, item_id = s4_ti("Milk")
        s4_check(prod_client, ti_id)
    else:
        gone = s4_store("Gone Store")
        s4_shop_at(gone)
        ti_id, item_id = s4_ti("Milk")
        s4_check(prod_client, ti_id)
        db.session.execute(db.text("DELETE FROM store WHERE id = :i"), {"i": gone.id})
        db.session.commit()
    prod_client.post(f"/stores/{c.id}/choose", headers=HX)
    body = trip_body(prod_client)
    assert f"/trip-items/{ti_id}/aisle" not in body  # no 📍 on that bought row
    r = s4_save(prod_client, ti_id, aisle_number="7")
    assert r.status_code == 200
    assert_no_leak(r)
    assert s4_mappings(store_id=c.id) == []


# ---------------------------------------------------------------------------
# Stage 4: double taps, races, repeated check-off / undo
# ---------------------------------------------------------------------------


def test_s4_race_same_item_store_saved_concurrently(prod_client, s4_one, inject_before_first_flush):
    store, ti_id, item_id = s4_one
    inject_before_first_flush(lambda c: c.execute(
        "INSERT INTO aisle_mapping (store_id, item_id, aisle_number, updated_at) "
        f"VALUES ({store.id}, {item_id}, 4, '2026-01-01 00:00:00')"))
    r = s4_save(prod_client, ti_id, aisle_number="5")
    assert r.status_code == 200
    assert_no_leak(r)
    assert len(s4_mappings()) == 1
    r = s4_save(prod_client, ti_id, aisle_number="5", headers={})
    assert r.status_code == 302
    assert s4_mappings() == [(store.id, item_id, 5, None)]


def test_s4_concurrent_saves_one_row_no_500(live_server, tmp_path):
    cookies, headers = _live_session(live_server)
    requests.post(f"{live_server}/stores/manual", data={"name": "Corner Shop"},
                  cookies=cookies, headers=headers, timeout=10)
    requests.post(f"{live_server}/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                  cookies=cookies, headers=headers, timeout=10)
    (ti_id,) = _sql(tmp_path, "SELECT id FROM trip_item")[0]
    responses = _hammer(live_server, f"/trip-items/{ti_id}/aisle", data={"aisle_number": "5"})
    assert all(r.status_code == 200 for r in responses)
    assert all("Traceback" not in r.text for r in responses)
    assert _sql(tmp_path, "SELECT store_id, aisle_number, section_label FROM aisle_mapping") \
        == [(1, 5, None)]
    responses = _hammer(live_server, f"/trip-items/{ti_id}/aisle",
                        data={"typed_location": "back WALL"})
    assert all(r.status_code == 200 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM aisle_mapping")[0][0] == 1


def test_s4_repeated_check_undo_check_prompt_and_learning(client, app):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    ti_id, item_id = s4_ti("Milk", "Dairy")
    for _ in range(3):
        assert s4_picker_open(s4_check(client, ti_id).get_data(as_text=True))
        client.post(f"/trip-items/{ti_id}/undo", headers=HX)
    s4_check(client, ti_id)
    s4_save(client, ti_id, typed_location="Deli")
    for _ in range(3):
        client.post(f"/trip-items/{ti_id}/undo", headers=HX)
        assert not s4_picker_open(s4_check(client, ti_id).get_data(as_text=True))
    assert s4_mappings() == [(store.id, item_id, None, "Deli")]
    assert counts()["purchases"] == 1
    trip = Trip.query.filter_by(status="active").one()
    client.post(f"/trips/{trip.id}/finish", headers=HX)
    client.post(f"/trips/{trip.id}/finish", headers=HX)
    assert s4_routes(store.id) == [[("section", "deli")]]


def test_s4_undone_and_skipped_items_are_not_observations(app):
    store = s4_store("Corner Shop")
    trip = s4_shop_at(store)
    items = {}
    for name in ("Front thing", "Aisle thing", "Skipped thing", "Deli thing", "Undone thing",
                 "Front again"):
        items[name] = s4_ti(name)
    s4_map(store, items["Front thing"][1], label="Front")
    s4_map(store, items["Aisle thing"][1], aisle=7)
    s4_map(store, items["Deli thing"][1], label="Deli")
    s4_map(store, items["Undone thing"][1], label="Bakery")
    s4_map(store, items["Front again"][1], label="FRONT")
    order = ["Front thing", "Undone thing", "Aisle thing", "Skipped thing", "Deli thing",
             "Front again"]
    for minute, name in enumerate(order):
        services.check_off(items[name][0], now=S4_T0 + timedelta(minutes=minute))
    services.undo_check_off(items["Undone thing"][0])
    services.finish_trip(trip.id, carry_over_unchecked=False)
    # No Bakery (undone), nothing for the skipped item; Front is one place.
    assert s4_routes(store.id) == [[("section", "front"), ("aisle", 7), ("section", "deli"),
                                    ("section", "front")]]


def test_s4_finish_twice_sequentially_learns_once(client, app):
    store = s4_store("Corner Shop")
    trip = s4_shop_at(store)
    ti_id, item_id = s4_ti("Milk")
    s4_map(store, item_id, label="Deli")
    s4_check(client, ti_id)
    for _ in range(3):
        r = client.post(f"/trips/{trip.id}/finish", headers=HX)
        assert r.status_code == 200
    assert s4_routes(store.id) == [[("section", "deli")]]


def test_s4_race_double_finish_learns_once(prod_client, app, monkeypatch):
    """BUG: finish_trip reads trip.status, then learns, then sets 'completed'
    with a plain UPDATE. If a second Finish tap commits in between (status
    completed + its learning), this request still learns again and its UPDATE
    succeeds (nothing to carry over, so no constraint trips): the section's
    observations become 2. Spec: "Finishing twice doesn't learn twice"."""
    store = s4_store("Corner Shop")
    trip = s4_shop_at(store)
    ti_id, item_id = s4_ti("Milk")
    s4_map(store, item_id, label="Deli")
    s4_check(prod_client, ti_id)
    trip_id, store_id = trip.id, store.id
    db.session.expire_all()

    # (Corrected: the other tap used to be simulated inside
    # learn_walking_order, which no longer exists. It now finishes the trip
    # just before this request's first write, the same moment in practice.)
    fired = []

    def other_tap_finished_first(conn_, cursor, statement, *args):
        if fired or not statement.lstrip().upper().startswith("UPDATE"):
            return
        fired.append(True)
        conn = sqlite3.connect(db_file(), timeout=5)
        try:
            conn.execute("UPDATE trip SET status='completed', completed_at='2026-06-01' "
                         "WHERE id=?", (trip_id,))
            conn.commit()
        finally:
            conn.close()

    event.listen(db.engine, "before_cursor_execute", other_tap_finished_first)
    try:
        r = prod_client.post(f"/trips/{trip_id}/finish", headers=HX)
    finally:
        event.remove(db.engine, "before_cursor_execute", other_tap_finished_first)
    assert fired
    assert r.status_code == 200
    assert_no_leak(r)
    assert s4_routes(store_id) == [[("section", "deli")]]
    assert Trip.query.filter_by(status="active").count() == 0


def test_s4_concurrent_finish_never_500_and_one_active_trip(live_server, tmp_path):
    cookies, headers = _live_session(live_server)
    requests.post(f"{live_server}/stores/manual", data={"name": "Corner Shop"},
                  cookies=cookies, headers=headers, timeout=10)
    for name in ("Milk", "Eggs"):
        requests.post(f"{live_server}/items", data={"name": name, "kind": "once", "page": "trip"},
                      cookies=cookies, headers=headers, timeout=10)
    (ti_id,) = _sql(tmp_path, "SELECT id FROM trip_item ORDER BY id LIMIT 1")[0]
    requests.post(f"{live_server}/trip-items/{ti_id}/aisle", data={"typed_location": "Deli"},
                  cookies=cookies, headers=headers, timeout=10)
    requests.post(f"{live_server}/trip-items/{ti_id}/check", cookies=cookies, headers=headers,
                  timeout=10)
    (trip_id,) = _sql(tmp_path, "SELECT id FROM trip")[0]
    responses = _hammer(live_server, f"/trips/{trip_id}/finish", data={"carry_over": "1"})
    assert all(r.status_code == 200 for r in responses)
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status='active'")[0][0] == 1
    # Finished exactly once: one completed trip, which the route learns from once.
    assert _sql(tmp_path, "SELECT COUNT(*) FROM trip WHERE status='completed'")[0][0] == 1


# ---------------------------------------------------------------------------
# Stage 4: chain estimates
# ---------------------------------------------------------------------------


def _s4_chain(n):
    return [s4_store("FreshWay Market", "FreshWay", f"{i} Main St") for i in range(n)]


def _s4_estimate(store, item_id):
    db.session.expire_all()
    est = services.estimate_from_chain(store, item_id)
    return None if est is None else (est["aisle_number"], est["section_label"], est["evidence"])


def test_s4_estimate_most_stores_then_recent_then_lowest(app):
    here, a, b, c, d = _s4_chain(5)
    _, item = s4_ti("Milk")
    s4_map(a, item, aisle=5, when=S4_T0)
    s4_map(b, item, aisle=5, when=S4_T0)
    s4_map(c, item, aisle=9, when=S4_T0 + timedelta(days=30))
    assert _s4_estimate(here, item) == (5, None, 2)
    s4_map(d, item, aisle=9, when=S4_T0 - timedelta(days=30))
    assert _s4_estimate(here, item) == (9, None, 2)  # 2-2 tie, 9 seen most recently


@pytest.mark.parametrize("insert_order", [0, 1])
def test_s4_estimate_same_updated_at_is_deterministic(app, insert_order):
    here, a, b, c = _s4_chain(4)
    _, item = s4_ti("Milk")
    spots = [(a, {"aisle": 9}), (b, {"aisle": 3}), (c, {"label": "Deli"})]
    for store, spot in (spots if insert_order == 0 else spots[::-1]):
        s4_map(store, item, when=S4_T0, **spot)
    assert _s4_estimate(here, item) == (3, None, 1)


def test_s4_estimate_case_variant_labels_vote_together(app):
    here, a, b, c = _s4_chain(4)
    _, item = s4_ti("Milk")
    s4_map(a, item, label="Deli", when=S4_T0)
    s4_map(b, item, label="DELI", when=S4_T0 + timedelta(minutes=1))
    s4_map(c, item, label="Bakery", when=S4_T0 + timedelta(days=9))
    est = _s4_estimate(here, item)
    assert est[1].casefold() == "deli" and est[2] == 2


def test_s4_estimate_many_stores(app):
    stores = _s4_chain(60)
    _, item = s4_ti("Milk")
    for i, store in enumerate(stores[1:]):
        s4_map(store, item, aisle=1 + i % 3, when=S4_T0 + timedelta(seconds=i))
    # 59 stores: aisles 1,2,3 repeating -> 1 has 20 votes, 2 and 3 have 20/19.
    assert _s4_estimate(stores[0], item)[2] == 20
    assert _s4_estimate(stores[0], item)[0] in (1, 2)
    assert AisleMapping.query.filter_by(store_id=stores[0].id).count() == 0


def test_s4_estimate_most_recent_uses_utc_not_local_clock(app, monkeypatch):
    """BUG: "most recently updated" compares naive-UTC datetimes with
    .timestamp(), which reinterprets them in the server's LOCAL time zone.
    Around a DST jump (e.g. America/New_York, 2026-03-08 02:00-03:00 does not
    exist locally) 02:30 sorts AFTER 03:10, so the older spot wins the tie."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    here, a, b = _s4_chain(3)
    _, item = s4_ti("Milk")
    s4_map(a, item, aisle=20, when=datetime(2026, 3, 8, 2, 30))   # older
    s4_map(b, item, aisle=30, when=datetime(2026, 3, 8, 3, 10))   # newer
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        result = _s4_estimate(here, item)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert result == (30, None, 1)


@pytest.mark.parametrize("chain_key", [None, ""])
def test_s4_independent_stores_never_estimate(client, app, chain_key):
    here = s4_store("FreshWay Market", None, "1 Main St")
    other = s4_store("FreshWay Market", None, "2 Main St")
    here.chain_key = chain_key
    other.chain_key = chain_key
    db.session.commit()
    s4_shop_at(here)
    ti_id, item = s4_ti("Milk", "Dairy")
    s4_map(other, item, aisle=5)
    assert _s4_estimate(here, item) is None
    body = trip_body(client)
    assert "Guess from other" not in body
    assert s4_headers(body) == [("Dairy", 1, True)]


def test_s4_confirmed_here_overrides_estimate_and_estimate_never_saved(client, app):
    here, other = _s4_chain(2)
    s4_shop_at(here)
    ti_id, item = s4_ti("Milk", "Dairy")
    s4_map(other, item, aisle=12)
    body = trip_body(client)
    assert "Guess from other FreshWay" in body and s4_headers(body) == [("Aisle 12", 1, False)]
    picker = client.get(f"/trip-items/{ti_id}/aisle", headers=HX).get_data(as_text=True)
    assert "Aisle 12 — yes" in picker
    assert s4_mappings(store_id=here.id) == []
    s4_save(client, ti_id, aisle_number="4")
    body = trip_body(client)
    assert "Guess from other" not in body and s4_headers(body) == [("Aisle 4", 1, False)]


def test_s4_actions_at_one_freshway_never_change_another(client, app):
    import seed
    seed.seed()
    maple = Store.query.filter_by(address="100 Maple Ave, Springfield").one()
    harbor = Store.query.filter_by(address="45 Harbor St, Shelbyville").one()
    corner = Store.query.filter(Store.chain_key.is_(None)).one()
    before = {s.id: s4_mappings(store_id=s.id) for s in (maple, corner)}
    orders_before = s4_orders(corner.id)
    client.post(f"/stores/{harbor.id}/choose", headers=HX)
    for item in Item.query.all():
        services.mark_running_low(item.id)
    tis = {ti.item.display_name: ti.id for ti in Trip.query.filter_by(status="active").one().trip_items}
    # Confirm a guess, change, forget, type a section, check off, finish.
    s4_save(client, tis["Milk"], aisle_number="2")
    s4_save(client, tis["Eggs"], aisle_number="40")
    s4_save(client, tis["Bread"], clear="1")
    s4_save(client, tis["Bananas"], typed_location="Front")
    s4_save(client, tis["Spinach"], section_label="Back wall")
    for name in ("Milk", "Bananas", "Eggs", "Spinach"):
        s4_check(client, tis[name])
    trip = Trip.query.filter_by(status="active").one()
    client.post(f"/trips/{trip.id}/finish", headers=HX, data={"carry_over": "1"})
    for s in (maple, corner):
        assert s4_mappings(store_id=s.id) == before[s.id]
    assert s4_orders(corner.id) == orders_before
    assert s4_routes(maple.id) == [] and s4_routes(corner.id) == []
    # Milk (Aisle 2), Bananas (Front), Eggs (Aisle 40), Spinach (Back wall).
    assert s4_routes(harbor.id) == [[("aisle", 2), ("section", "front"), ("aisle", 40),
                                     ("section", "back wall")]]


# ---------------------------------------------------------------------------
# Stage 4: sorting
# ---------------------------------------------------------------------------


def test_s4_sorting_1000_items_aisles_sections_categories(prod_client, app):
    store = s4_store("Big Store")
    trip = s4_shop_at(store)
    db.session.add_all([SectionOrder(store_id=store.id, section_label="Deli", walking_position=7.5,
                                     observations=2),
                        SectionOrder(store_id=store.id, section_label="Front", walking_position=0.0,
                                     observations=2)])
    rows = []
    for i in range(1000):
        name = f"Thing {i:04}"
        item = Item(display_name=name, normalized_name=name.lower(),
                    category=services.CATEGORIES[i % len(services.CATEGORIES)], is_staple=True)
        db.session.add(item)
        db.session.flush()
        db.session.add(TripItem(trip_id=trip.id, item_id=item.id))
        kind = i % 5
        if kind in (0, 1):
            rows.append(AisleMapping(store_id=store.id, item_id=item.id, aisle_number=1 + (i // 5 * 2 + kind) % 200))
        elif kind == 2:
            rows.append(AisleMapping(store_id=store.id, item_id=item.id,
                                     section_label=["Deli", "Front", "Zebra", "apple cart"][i % 4]))
    db.session.add_all(rows)
    db.session.commit()
    r = prod_client.get("/trip")
    assert r.status_code == 200
    headers = s4_headers(r.get_data(as_text=True))
    assert sum(count for _, count, _ in headers) == 1000
    labels = [h[0] for h in headers]
    aisles = [int(label.split()[1]) for label in labels if label.startswith("Aisle ")]
    assert aisles == sorted(aisles) and len(aisles) == len(set(aisles))
    assert labels.index("Front") < labels.index("Aisle 1")
    assert labels.index("Aisle 7") < labels.index("Deli") < labels.index("Aisle 8")
    tail = labels[labels.index("Aisle 200") + 1:]
    category_part = [label for label in tail if label in services.CATEGORIES]
    assert category_part == [c for c in services.CATEGORIES if c in category_part]
    assert tail[-2:] == ["apple cart", "Zebra"]
    assert all(by_cat for label, _, by_cat in headers if label in category_part)
    assert not any(by_cat for label, _, by_cat in headers if label not in category_part)


def test_s4_category_items_join_matching_confirmed_section(client, app):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    a_ti, a = s4_ti("Apples", "Produce")
    b_ti, b = s4_ti("Bananas", "Produce")
    s4_map(store, a, label="produce")
    headers = s4_headers(trip_body(client))
    assert len(headers) == 1 and headers[0][0].casefold() == "produce" and headers[0][1] == 2
    assert headers[0][2] is False


def test_s4_weird_learned_positions_sort_deterministically(client, app):
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    db.session.add_all([
        SectionOrder(store_id=store.id, section_label="Tie B", walking_position=3.0, observations=1),
        SectionOrder(store_id=store.id, section_label="tie a", walking_position=3.0, observations=1),
        SectionOrder(store_id=store.id, section_label="Way past", walking_position=1e9,
                     observations=1),
        SectionOrder(store_id=store.id, section_label="Negative", walking_position=-5.0,
                     observations=1),
    ])
    db.session.commit()
    for label in ("Tie B", "tie a", "Way past", "Negative"):
        _, item = s4_ti(f"x {label}")
        s4_map(store, item, label=label)
    _, item = s4_ti("Aisle three thing")
    s4_map(store, item, aisle=3)
    labels = [h[0] for h in s4_headers(trip_body(client))]
    assert labels[:4] == ["Negative", "Aisle 3", "tie a", "Tie B"]
    assert labels[-1] == "Way past"


# ---------------------------------------------------------------------------
# Stage 4: CSRF and GET safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, "", "bogus"])
def test_s4_csrf_required_on_aisle_save(csrf_app, token):
    client = csrf_app.test_client()
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    ti_id, _ = s4_ti("Milk")
    client.get("/trip")
    headers = dict(HX)
    if token is not None:
        headers["X-CSRFToken"] = token
    for data in ({"aisle_number": "5"}, {"clear": "1"}, {"typed_location": "Deli"}):
        r = s4_save(client, ti_id, headers=headers, **data)
        assert r.status_code == 400
        assert_no_leak(r)
    r = client.post(f"/trip-items/{ti_id}/aisle", data={"aisle_number": "5"})
    assert r.status_code == 400
    assert s4_mappings() == []
    good = _csrf_token(client)
    r = s4_save(client, ti_id, headers={**HX, "X-CSRFToken": good}, aisle_number="5")
    assert r.status_code == 200
    assert len(s4_mappings()) == 1


def test_s4_picker_forms_carry_csrf_and_get_changes_nothing(csrf_app):
    client = csrf_app.test_client()
    store = s4_store("Corner Shop")
    s4_shop_at(store)
    ti_id, _ = s4_ti("Milk")
    before = counts()
    for _ in range(3):
        body = client.get(f"/trip-items/{ti_id}/aisle").get_data(as_text=True)
        client.get(f"/trip-items/{ti_id}/aisle", headers=HX)
    assert counts() == before and s4_mappings() == [] and s4_orders(store.id) == {}
    picker = body.split('id="aisle-picker"', 1)[1].split("</section>", 1)[0]
    assert picker.count("<form") == picker.count('name="csrf_token"') == 2


# ===== STAGE 5 BREAKER TESTS =====
# Adversarial tests for Stage 5: login, production settings, smart nudges,
# sample history and restarts. Dates are fixed; the wrong-password delay is
# patched to 0 except in the one test that checks it.

from datetime import date  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

import app as app_module  # noqa: E402
import seed as seed_module  # noqa: E402
from app import create_app  # noqa: E402

S5_PW = "correct horse battery staple"
S5_TODAY = date(2026, 6, 30)
S5_NOW = datetime(2026, 6, 30, 12, 0, 0)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(self), camera=(), microphone=()",
}


@pytest.fixture
def s5_pw(app, monkeypatch):
    """The normal test app, with a password and no wrong-password delay."""
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    app.config["APP_PASSWORD"] = S5_PW
    return app


@pytest.fixture
def s5_csrf_pw(csrf_app, monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    csrf_app.config["APP_PASSWORD"] = S5_PW
    return csrf_app


def s5_forget_cached_csrf():
    """The fixtures keep one app context open, so Flask-WTF's per-request
    token cache in `g` would outlive the session.clear() done by login and
    logout. A real server gets a fresh `g` per request; mimic that."""
    from flask import g
    g.pop("csrf_token", None)


def s5_login(client, password=S5_PW, next_page=None, **extra):
    data = {"password": password, **extra}
    if next_page is not None:
        data["next"] = next_page
    return client.post("/login", data=data)


def s5_logged_in(client):
    r = client.get("/pantry")
    return r.status_code == 200


def s5_browser_target(location):
    """Where a browser would really go: browsers delete tab/CR/LF from URLs."""
    cleaned = re.sub(r"[\t\r\n]", "", location).replace("\\", "/")
    return urlsplit(cleaned)


def s5_prod_app(tmp_path, monkeypatch, **cfg):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    base = {"SECRET_KEY": "k" * 40, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'prod.db'}",
            "APP_PASSWORD": S5_PW, "WTF_CSRF_ENABLED": False}
    base.update(cfg)
    return create_app(base)


def s5_buy(item, *when):
    for moment in when:
        db.session.add(PurchaseHistory(item_id=item.id, purchased_at=moment))
    db.session.commit()


def s5_days_ago(*days, hour=12):
    return [datetime(S5_TODAY.year, S5_TODAY.month, S5_TODAY.day, hour) - timedelta(days=d) for d in days]


def s5_names(today=S5_TODAY):
    return [s["item"].display_name for s in services.get_restock_suggestions(today=today)]


@pytest.fixture
def s5_clock(monkeypatch):
    """Route-level tests: services' 'now' is fixed to S5_NOW."""
    monkeypatch.setattr(services, "utc_now", lambda: S5_NOW)


def s5_nudge_section(body):
    if 'id="restock-title"' not in body:
        return ""
    return body.split('aria-labelledby="restock-title"', 1)[1].split("</section>", 1)[0]


# ---------------------------------------------------------------------------
# Login: open redirects via next
# ---------------------------------------------------------------------------

S5_OFFSITE_NEXT = [
    "//evil.com", "/\\evil.com", "\\\\evil.com", "https://evil.com", "http:/evil.com",
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", " //evil.com", "///evil.com",
    "/\\/evil.com", "data:text/html,hi", "evil.com", "",
]


@pytest.mark.parametrize("next_page", S5_OFFSITE_NEXT)
def test_s5_next_offsite_never_followed_after_login(s5_pw, next_page):
    client = s5_pw.test_client()
    r = s5_login(client, next_page=next_page)
    assert r.status_code == 302
    target = s5_browser_target(r.headers["Location"])
    assert target.scheme == "" and target.netloc == ""
    assert s5_logged_in(client)


@pytest.mark.parametrize("next_page", ["/\t/evil.com", "/\t\t/evil.com", "/\t/\t/evil.com"])
def test_s5_next_with_tab_is_not_an_open_redirect(s5_pw, next_page):
    """BUG: Werkzeug drops the tab, so "/\\t/evil.com" becomes Location: //evil.com."""
    client = s5_pw.test_client()
    r = s5_login(client, next_page=next_page)
    assert r.status_code == 302
    assert s5_browser_target(r.headers["Location"]).netloc == "", r.headers["Location"]
    # Same trick as a link for someone who is already logged in.
    r = client.get("/login", query_string={"next": next_page})
    assert s5_browser_target(r.headers["Location"]).netloc == "", r.headers["Location"]


@pytest.mark.parametrize("next_page", ["/\n/evil.com", "/\r/evil.com", "/trip\r\nSet-Cookie: x=1"])
def test_s5_next_with_newline_is_friendly_not_500(prod_client, app, monkeypatch, next_page):
    """BUG: a newline in next reaches the Location header -> ValueError -> 500."""
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    app.config["APP_PASSWORD"] = S5_PW
    r = s5_login(prod_client, next_page=next_page)
    assert r.status_code == 302
    assert "\n" not in r.headers["Location"] and "\r" not in r.headers["Location"]
    assert "Set-Cookie" not in r.headers.get("Location", "")
    r = prod_client.get("/login", query_string={"next": next_page})
    assert r.status_code == 302


@pytest.mark.parametrize("next_page", ["/trip", "/trip?x=1&y=2", "/stores?locate=1", "/pantry#top"])
def test_s5_next_same_site_path_is_kept(s5_pw, next_page):
    r = s5_login(s5_pw.test_client(), next_page=next_page)
    assert r.headers["Location"] == next_page


def test_s5_logged_out_get_remembers_page_and_returns_there(s5_pw):
    client = s5_pw.test_client()
    r = client.get("/stores?locate=1")
    assert r.status_code == 302
    login_url = r.headers["Location"]
    assert login_url.startswith("/login?next=")
    body = client.get(login_url).get_data(as_text=True)
    hidden = htmllib.unescape(re.search(r'name="next" value="([^"]*)"', body).group(1))
    r = s5_login(client, next_page=hidden)
    assert r.headers["Location"] == "/stores?locate=1"


@pytest.mark.parametrize("next_page", ["/login", "/logout", "/login?next=//evil.com"])
def test_s5_next_pointing_at_login_or_logout_has_no_loop(s5_pw, next_page):
    client = s5_pw.test_client()
    r = s5_login(client, next_page=next_page)
    assert r.status_code == 302
    location = r.headers["Location"]
    for _ in range(3):
        if not location.startswith("/login"):
            break
        r = client.get(location)
        location = r.headers.get("Location", "")
    assert s5_browser_target(location).netloc == ""
    assert s5_logged_in(client)


def test_s5_very_long_next_does_not_crash(prod_client, app, monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    app.config["APP_PASSWORD"] = S5_PW
    r = s5_login(prod_client, next_page="/" + "a" * 20000)
    assert r.status_code == 302
    assert_no_leak(r)


# ---------------------------------------------------------------------------
# Login: passwords
# ---------------------------------------------------------------------------

S5_WRONG = ["", " ", " " * 12, S5_PW.upper(), S5_PW + " ", " " + S5_PW, S5_PW[:-1],
            S5_PW + "\x00", "\x00", "a" * 100_000, "🥛" * 50, S5_PW.replace(" ", " ")]


@pytest.mark.parametrize("password", S5_WRONG, ids=range(len(S5_WRONG)))
def test_s5_wrong_passwords_rejected_friendly(s5_pw, password):
    client = s5_pw.test_client()
    r = s5_login(client, password=password)
    assert r.status_code == 401
    body = r.get_data(as_text=True)
    assert "That password isn" in body
    assert S5_PW not in body
    if len(password.strip()) > 3:
        assert htmllib.escape(password) not in body  # typed password not echoed
    assert_no_leak(r)
    assert not s5_logged_in(client)


def test_s5_missing_password_field_rejected(s5_pw):
    client = s5_pw.test_client()
    r = client.post("/login", data={"next": "/trip"})
    assert r.status_code == 401
    assert not s5_logged_in(client)


def test_s5_unicode_password_works(s5_pw):
    pw = "Grüße 🥛🥚 café ñandú"
    s5_pw.config["APP_PASSWORD"] = pw
    client = s5_pw.test_client()
    assert s5_login(client, password=pw).status_code == 302
    assert s5_logged_in(client)


def test_s5_wrong_password_is_delayed(app):
    app.config["APP_PASSWORD"] = S5_PW
    client = app.test_client()
    started = time.perf_counter()
    r = s5_login(client, password="guess")
    assert r.status_code == 401
    assert time.perf_counter() - started >= 0.9 * app_module.WRONG_PASSWORD_DELAY_SECONDS
    started = time.perf_counter()
    assert s5_login(client).status_code == 302
    assert time.perf_counter() - started < 0.5


def test_s5_password_never_in_any_response_url_or_cookie(s5_pw):
    client = s5_pw.test_client()
    seen = []
    seen.append(client.get("/login?next=/trip"))
    seen.append(s5_login(client, password="nope", next_page="/trip"))
    r = s5_login(client, next_page="/trip")
    seen.append(r)
    assert S5_PW not in r.headers["Location"]
    for path in ("/pantry", "/trip", "/stores", "/nope"):
        seen.append(client.get(path))
    for response in seen:
        assert S5_PW not in response.get_data(as_text=True)
        assert all(S5_PW not in value for value in response.headers.values())
    cookie = client.get_cookie("session").value
    data = s5_pw.session_interface.get_signing_serializer(s5_pw).loads(cookie)
    assert S5_PW not in json.dumps(data)


def test_s5_get_login_when_logged_in_redirects(s5_pw):
    client = s5_pw.test_client()
    s5_login(client)
    r = client.get("/login")
    assert r.status_code == 302 and r.headers["Location"] == "/pantry"


def test_s5_no_password_means_no_login_and_no_logout_button(app):
    client = app.test_client()
    assert client.get("/pantry").status_code == 200
    assert "Log out" not in client.get("/pantry").get_data(as_text=True)
    r = client.get("/login?next=//evil.com")
    assert r.status_code == 302 and r.headers["Location"] == "/pantry"


def test_s5_logout_button_shown_with_password(s5_pw):
    client = s5_pw.test_client()
    s5_login(client)
    body = client.get("/pantry").get_data(as_text=True)
    assert 'action="/logout"' in body and "Log out" in body


# ---------------------------------------------------------------------------
# Login: CSRF, sessions, logout
# ---------------------------------------------------------------------------


def test_s5_login_requires_csrf(s5_csrf_pw):
    client = s5_csrf_pw.test_client()
    body = client.get("/login").get_data(as_text=True)
    r = s5_login(client)
    assert r.status_code == 400
    assert not s5_logged_in(client)
    r = s5_login(client, csrf_token="bogus")
    assert r.status_code == 400
    token = re.search(r'name="csrf_token" value="([^"]+)"', body).group(1)
    r = s5_login(client, csrf_token=token)
    assert r.status_code == 302
    assert s5_logged_in(client)


def test_s5_csrf_token_still_works_after_login(s5_csrf_pw):
    client = s5_csrf_pw.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      client.get("/login").get_data(as_text=True)).group(1)
    s5_login(client, csrf_token=token)
    s5_forget_cached_csrf()
    token = _csrf_token(client)
    r = client.post("/items", data={"name": "Milk"}, headers={**HX, "X-CSRFToken": token})
    assert r.status_code == 200 and Item.query.count() == 1


def test_s5_session_data_before_login_does_not_survive(s5_pw):
    client = s5_pw.test_client()
    with client.session_transaction() as sess:
        sess["planted"] = "attacker"
        sess["_flashes"] = [("success", "planted flash")]
    s5_login(client)
    with client.session_transaction() as sess:
        assert "planted" not in sess
        assert "_flashes" not in sess
        assert sess.permanent


@pytest.mark.parametrize("value", ["", "0" * 32, "x", "f" * 64])
def test_s5_forged_login_value_rejected(prod_client, app, value):
    app.config["APP_PASSWORD"] = S5_PW
    with prod_client.session_transaction() as sess:
        sess["login"] = value
    r = prod_client.get("/pantry")
    assert r.status_code in (302, 400, 401)
    assert r.status_code != 200
    assert_no_leak(r)


def test_s5_cookie_signed_with_other_key_rejected(s5_pw, tmp_path):
    other = create_app({"TESTING": True, "SECRET_KEY": "another-key-entirely",
                        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'other.db'}",
                        "WTF_CSRF_ENABLED": False, "APP_PASSWORD": S5_PW})
    other_client = other.test_client()
    s5_login(other_client)
    client = s5_pw.test_client()
    client.set_cookie("session", other_client.get_cookie("session").value)
    assert client.get("/pantry").status_code == 302


def test_s5_password_change_logs_out_old_cookies(s5_pw):
    client = s5_pw.test_client()
    s5_login(client)
    old_cookie = client.get_cookie("session").value
    s5_pw.config["APP_PASSWORD"] = S5_PW + " v2"
    assert client.get("/pantry").status_code == 302
    replay = s5_pw.test_client()
    replay.set_cookie("session", old_cookie)
    assert replay.get("/pantry").status_code == 302
    assert s5_login(client, password=S5_PW + " v2").status_code == 302
    assert s5_logged_in(client)


def test_s5_logout_by_get_does_nothing(s5_pw):
    client = s5_pw.test_client()
    s5_login(client)
    r = client.get("/logout")
    assert r.status_code == 405
    assert s5_logged_in(client)


def test_s5_logout_needs_csrf_and_then_pages_need_login(s5_csrf_pw):
    client = s5_csrf_pw.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"',
                      client.get("/login").get_data(as_text=True)).group(1)
    s5_login(client, csrf_token=token)
    assert client.post("/logout").status_code == 400
    s5_forget_cached_csrf()
    assert s5_logged_in(client)
    token = _csrf_token(client)
    r = client.post("/logout", data={"csrf_token": token})
    assert r.status_code == 302 and r.headers["Location"] == "/login"
    assert client.get("/pantry").status_code == 302
    assert client.get("/trip", headers=HX).status_code == 401


def test_s5_logged_out_htmx_gets_401_and_hx_redirect(s5_pw):
    client = s5_pw.test_client()
    for method, path in [("get", "/pantry"), ("get", "/items/suggest?name=mi"),
                         ("post", "/items"), ("get", "/trip-items/1/aisle")]:
        r = getattr(client, method)(path, headers=HX)
        assert r.status_code == 401
        assert r.headers["HX-Redirect"] == "/login"
        assert "next" not in r.headers["HX-Redirect"]


S5_POSTS = ["/items", "/items/1/running-low", "/items/1/edit", "/items/1/remove",
            "/trip-items/1/check", "/trip-items/1/undo", "/trip-items/1/remove",
            "/trip-items/1/aisle", "/trips/1/finish", "/stores/manual", "/stores/1/choose",
            "/stores/1/favorite", "/stores/choose-nearby", "/stores/nearby"]


@pytest.mark.parametrize("htmx", [True, False])
def test_s5_logged_out_posts_change_nothing(s5_pw, fake_overpass, htmx):
    calls = fake_overpass([])
    milk = staple("Milk")
    store = Store(name="Shop", is_favorite=False)
    db.session.add(store)
    db.session.commit()
    services.mark_running_low(milk.id)
    db.session.commit()
    before = counts()
    client = s5_pw.test_client()
    data = {"name": "Evil", "kind": "staple", "category": "Dairy", "aisle_number": "3",
            "carry_over": "1", "osm_id": "node/1", "latitude": "40", "longitude": "-74",
            "accuracy": "10"}
    for path in S5_POSTS:
        r = client.post(path, data=data, headers=HX if htmx else {})
        assert r.status_code == (401 if htmx else 302), path
        if not htmx:
            assert r.headers["Location"] == "/login"
    assert counts() == before
    db.session.expire_all()
    assert db.session.get(Item, milk.id).display_name == "Milk"
    assert db.session.get(Store, store.id).is_favorite is False
    assert Store.query.count() == 1 and calls == []


def test_s5_static_files_reachable_when_logged_out(s5_pw):
    client = s5_pw.test_client()
    for path in ("/static/css/app.css", "/static/js/location.js"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers.get("Cache-Control") != "no-store"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
    r = client.get("/static/../app.py")
    assert r.status_code in (302, 404)
    assert "SECRET_KEY" not in r.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Headers on every kind of response
# ---------------------------------------------------------------------------


def _assert_headers(r, no_store=True):
    for name, value in SECURITY_HEADERS.items():
        assert r.headers.get(name) == value, (r.status_code, name)
    if no_store:
        assert r.headers.get("Cache-Control") == "no-store", r.status_code


def test_s5_security_headers_on_all_responses(prod_client, app, monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    app.config["APP_PASSWORD"] = S5_PW
    _assert_headers(prod_client.get("/pantry"))               # 302 to login
    _assert_headers(prod_client.get("/pantry", headers=HX))   # 401
    _assert_headers(prod_client.get("/login"))                # 200
    _assert_headers(s5_login(prod_client, password="x"))      # 401
    _assert_headers(s5_login(prod_client))                    # 302
    _assert_headers(prod_client.get("/pantry"))               # 200
    _assert_headers(prod_client.get("/nope"))                 # 404
    _assert_headers(prod_client.get("/logout"))               # 405

    def boom():
        raise RuntimeError("secret internals")
    monkeypatch.setattr(services, "get_pantry_rows", boom)
    r = prod_client.get("/pantry")
    assert r.status_code == 500
    _assert_headers(r)
    assert "secret internals" not in r.get_data(as_text=True)
    assert_no_leak(r)


def test_s5_security_headers_on_csrf_error(s5_csrf_pw):
    client = s5_csrf_pw.test_client()
    r = s5_login(client)
    assert r.status_code == 400
    _assert_headers(r)
    assert_no_leak(r)


def test_s5_no_password_still_sends_security_headers(prod_client, app):
    for r in (prod_client.get("/pantry"), prod_client.get("/nope"), prod_client.post("/pantry")):
        _assert_headers(r, no_store=False)


# ---------------------------------------------------------------------------
# Production settings
# ---------------------------------------------------------------------------


def test_s5_production_cookie_and_hsts(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    prod = s5_prod_app(tmp_path, monkeypatch)
    assert prod.debug is False
    client = prod.test_client()
    r = client.get("/nope")
    assert r.headers["Strict-Transport-Security"].startswith("max-age=")
    r = client.post("/login", data={"password": S5_PW})
    assert r.status_code == 302
    cookie = r.headers["Set-Cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Expires=" in cookie  # permanent: survives closing the browser
    _assert_headers(r)


@pytest.mark.parametrize("key", ["", "change-me", "dev", "secret", "short-key", "a" * 31])
def test_s5_production_refuses_weak_secret_key(tmp_path, monkeypatch, key):
    with pytest.raises(RuntimeError):
        s5_prod_app(tmp_path, monkeypatch, SECRET_KEY=key)


@pytest.mark.parametrize("password", ["", "short", "a" * 11])
def test_s5_production_refuses_short_password(tmp_path, monkeypatch, password):
    with pytest.raises(RuntimeError):
        s5_prod_app(tmp_path, monkeypatch, APP_PASSWORD=password)


def test_s5_production_refuses_missing_password_from_env(tmp_path, monkeypatch):
    """Real start-up (no test_config): APP_PASSWORD missing must stop the app."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "k" * 40)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'env.db'}")
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    with pytest.raises(RuntimeError):
        create_app()


def test_s5_production_debug_forced_off_even_with_flask_debug(tmp_path, monkeypatch):
    """BUG: Flask reads FLASK_DEBUG when the app object is made, so FLASK_DEBUG=1
    in .env turns app.debug on under a WSGI server (e.g. PythonAnywhere) even
    with APP_ENV=production. Spec: "Debug never on" in production; the
    .env.example even says FLASK_DEBUG is "Ignored when APP_ENV=production"."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("FLASK_DEBUG", "1")
    prod = create_app({"SECRET_KEY": "k" * 40, "APP_PASSWORD": S5_PW,
                       "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'dbg.db'}"})
    assert prod.debug is False
    assert not prod.config.get("DEBUG")


# ---------------------------------------------------------------------------
# Smart nudges: the calculation
# ---------------------------------------------------------------------------


def test_s5_nudge_same_day_purchases_are_one_day(app):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(10, 10, 10, hour=8), *s5_days_ago(10, hour=20))
    assert s5_names() == []
    s5_buy(milk, *s5_days_ago(17))
    rows = services.get_restock_suggestions(today=S5_TODAY)
    assert [(r["usual_days"], r["days_since_last"]) for r in rows] == [(7, 10)]


def test_s5_nudge_midnight_boundary(app):
    milk = staple("Milk")
    last = datetime(2026, 6, 29, 0, 0, 0)
    s5_buy(milk, datetime(2026, 6, 28, 23, 59, 59), last)
    rows = services.get_restock_suggestions(today=S5_TODAY)
    assert [(r["usual_days"], r["days_since_last"]) for r in rows] == [(1, 1)]
    # A second later on the same day as the last purchase: not due yet.
    assert services.get_restock_suggestions(today=date(2026, 6, 29)) == []


def test_s5_nudge_singular_day_wording(client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(2, 1))
    section = s5_nudge_section(client.get("/pantry").get_data(as_text=True))
    text = " ".join(re.sub(r"<[^>]+>", " ", section).split())
    assert "Usually every 1 day · last bought 1 day ago" in text


def test_s5_nudge_future_dated_purchase_no_crash(client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20, -5))
    assert s5_names() == []
    s5_buy(staple("Eggs"), datetime(9999, 12, 31), datetime(1, 1, 1))
    r = client.get("/pantry")
    assert r.status_code == 200
    assert "Probably running low?" not in r.get_data(as_text=True)


def test_s5_nudge_one_off_never_then_staple_counts_old_history(client, app):
    add(client, "Kombucha", kind="once", page="trip")
    item = Item.query.filter_by(normalized_name="kombucha").one()
    s5_buy(item, *s5_days_ago(30, 20))
    assert s5_names() == []
    add(client, "kombucha", kind="staple")
    db.session.expire_all()
    assert db.session.get(Item, item.id).is_staple
    # It may now be on the trip from the one-off add; take it off first.
    trip = services.get_active_trip()
    if trip is not None:
        for ti in list(trip.trip_items):
            client.post(f"/trip-items/{ti.id}/remove", headers=HX)
    assert s5_names() == ["Kombucha"]


def test_s5_nudge_hidden_for_items_on_trip_needed_or_bought(app):
    milk, eggs = staple("Milk"), staple("Eggs")
    s5_buy(milk, *s5_days_ago(30, 20))
    s5_buy(eggs, *s5_days_ago(30, 20))
    assert sorted(s5_names()) == ["Eggs", "Milk"]
    services.mark_running_low(milk.id)
    services.mark_running_low(eggs.id)
    trip_item = TripItem.query.filter_by(item_id=eggs.id).one()
    services.check_off(trip_item.id, now=datetime(2026, 6, 30, 9))
    assert s5_names() == []


def test_s5_nudge_undo_then_redo(client, app):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20))
    services.mark_running_low(milk.id)
    ti = TripItem.query.filter_by(item_id=milk.id).one()
    services.check_off(ti.id, now=datetime(2026, 6, 30, 9))
    client.post(f"/trip-items/{ti.id}/undo", headers=HX)
    assert PurchaseHistory.query.count() == 2
    services.check_off(ti.id, now=datetime(2026, 6, 30, 10))
    services.finish_trip(ti.trip_id, False)
    assert PurchaseHistory.query.count() == 3
    assert s5_names() == []                       # bought today
    # Days: May 31, Jun 10, Jun 30 -> gaps 10 and 20 -> every 15 days.
    assert services.get_restock_suggestions(today=date(2026, 7, 14)) == []
    rows = services.get_restock_suggestions(today=date(2026, 7, 15))
    assert [(r["usual_days"], r["days_since_last"]) for r in rows] == [(15, 15)]


def test_s5_nudge_order_overdue_ratio_then_name(app):
    names = ["banana", "Apple", "cherry", "Date"]
    items = {n: staple(n) for n in names}
    s5_buy(items["banana"], *s5_days_ago(20, 10))   # ratio 1.0
    s5_buy(items["Apple"], *s5_days_ago(20, 10))    # ratio 1.0
    s5_buy(items["cherry"], *s5_days_ago(14, 7))    # ratio 1.0
    s5_buy(items["Date"], *s5_days_ago(15, 10))     # ratio 2.0
    assert s5_names() == ["Date", "Apple", "banana", "cherry"]


def test_s5_nudge_renamed_item_keeps_history(client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20))
    client.post(f"/items/{milk.id}/edit", data={"name": "Oat Milk", "category": "Dairy"}, headers=HX)
    section = s5_nudge_section(client.get("/pantry").get_data(as_text=True))
    assert "Oat Milk" in section and 'aria-label="Add Oat Milk to trip"' in section


def test_s5_nudge_removed_item_not_suggested_and_stale_button_safe(prod_client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20))
    assert "Milk" in s5_nudge_section(prod_client.get("/pantry").get_data(as_text=True))
    prod_client.post(f"/items/{milk.id}/remove", headers=HX)
    assert "Probably running low?" not in prod_client.get("/pantry").get_data(as_text=True)
    for _ in range(2):  # stale nudge button tapped twice
        r = prod_client.post(f"/items/{milk.id}/running-low", headers=HX)
        assert r.status_code == 200
        assert_no_leak(r)
    assert TripItem.query.filter_by(item_id=milk.id).count() <= 1
    assert PurchaseHistory.query.count() == 2


def test_s5_nudge_html_in_names_is_escaped(client, app, s5_clock):
    payload = '<img src=x onerror=alert(1)>"\'&'
    evil = staple(payload)
    s5_buy(evil, *s5_days_ago(30, 20))
    body = client.get("/pantry").get_data(as_text=True)
    section = s5_nudge_section(body)
    assert "<img src=x" not in section
    assert "&lt;img src=x onerror=alert(1)&gt;" in section
    assert '"Add <img' not in section
    label = re.search(r'aria-label="(Add [^"]*to trip)"', section).group(1)
    assert htmllib.unescape(label) == f"Add {payload} to trip"


def test_s5_nudge_add_to_trip_double_tap_and_on_trip(client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20))
    body = client.get("/pantry").get_data(as_text=True)
    section = s5_nudge_section(body)
    assert "Probably running low?" in body and "Based on how often you usually buy these" in body
    assert f'hx-post="/items/{milk.id}/running-low"' in section
    for _ in range(3):
        r = client.post(f"/items/{milk.id}/running-low", headers=HX)
        assert r.status_code == 200
    assert TripItem.query.filter_by(item_id=milk.id).count() == 1
    assert Trip.query.count() == 1
    body = r.get_data(as_text=True)
    assert "Probably running low?" not in body
    assert "On trip" in body


def test_s5_nudge_stale_button_after_added_elsewhere(client, app, s5_clock):
    milk = staple("Milk")
    s5_buy(milk, *s5_days_ago(30, 20))
    add(client, "milk", kind="once", page="trip")  # added from the Trip page
    r = client.post(f"/items/{milk.id}/running-low", headers=HX)
    assert r.status_code == 200
    assert "already on your trip" in r.get_data(as_text=True)
    assert TripItem.query.filter_by(item_id=milk.id).count() == 1


def test_s5_nudge_5000_purchases_200_staples_fast(prod_client, app, s5_clock):
    items = []
    for i in range(200):
        items.append(Item(display_name=f"Staple {i:03}", normalized_name=f"staple {i:03}",
                          category="Other", is_staple=True))
    db.session.add_all(items)
    db.session.flush()
    rows = [PurchaseHistory(item_id=item.id, purchased_at=S5_NOW - timedelta(days=30 + k * 3))
            for item in items for k in range(25)]
    db.session.add_all(rows)
    db.session.commit()
    assert PurchaseHistory.query.count() == 5000
    started = time.perf_counter()
    r = prod_client.get("/pantry")
    elapsed = time.perf_counter() - started
    assert r.status_code == 200
    assert elapsed < 1.5, elapsed
    assert s5_nudge_section(r.get_data(as_text=True)).count("to trip\"") == 200


def test_s5_nudge_hidden_when_nothing_due(client, app, s5_clock):
    staple("Milk")
    s5_buy(staple("Eggs"), *s5_days_ago(10, 3))
    body = client.get("/pantry").get_data(as_text=True)
    assert "Probably running low?" not in body and 'id="restock-title"' not in body


# ---------------------------------------------------------------------------
# seed.py --sample-history
# ---------------------------------------------------------------------------


def test_s5_sample_history_twice_adds_once(app):
    seed_module.seed()
    assert PurchaseHistory.query.count() == 0  # plain seed adds no purchases
    assert seed_module.seed_sample_history(today=S5_NOW) == 9
    assert seed_module.seed_sample_history(today=S5_NOW) == 0
    seed_module.seed()
    assert PurchaseHistory.query.count() == 9
    rows = services.get_restock_suggestions(today=S5_TODAY)
    # Coffee is 20/14 = 1.43x late, Milk 9/7 = 1.29x; Eggs (4 of 10 days) not due.
    assert [(r["item"].display_name, r["usual_days"], r["days_since_last"]) for r in rows] == [
        ("Coffee", 14, 20), ("Milk", 7, 9)]


def test_s5_sample_history_skipped_with_real_history(app):
    seed_module.seed()
    bread = Item.query.filter_by(normalized_name="bread").one()
    s5_buy(bread, S5_NOW)
    assert seed_module.seed_sample_history(today=S5_NOW) == 0
    assert PurchaseHistory.query.count() == 1


@pytest.mark.parametrize("change", ["rename", "remove"])
def test_s5_sample_history_after_milk_renamed_or_removed(client, app, change):
    seed_module.seed()
    milk = Item.query.filter_by(normalized_name="milk").one()
    if change == "rename":
        client.post(f"/items/{milk.id}/edit", data={"name": "Whole Milk", "category": "Dairy"}, headers=HX)
    else:
        client.post(f"/items/{milk.id}/remove", headers=HX)
    assert seed_module.seed_sample_history(today=S5_NOW) == 6
    assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 0


def test_s5_sample_history_on_empty_db_without_staples(app):
    assert seed_module.seed_sample_history(today=S5_NOW) == 0
    assert PurchaseHistory.query.count() == 0


# ---------------------------------------------------------------------------
# Restarts
# ---------------------------------------------------------------------------


def test_s5_data_and_login_survive_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)
    config = {"TESTING": True, "SECRET_KEY": "restart-secret-key-0123456789abcdef",
              "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'restart.db'}",
              "WTF_CSRF_ENABLED": False, "APP_PASSWORD": S5_PW}
    first = create_app(dict(config))
    client = first.test_client()
    s5_login(client)
    client.post("/items", data={"name": "Saffron"}, headers=HX)
    cookie = client.get_cookie("session").value
    with first.app_context():
        db.engine.dispose()

    second = create_app(dict(config))
    client2 = second.test_client()
    client2.set_cookie("session", cookie)
    r = client2.get("/pantry")
    assert r.status_code == 200
    assert "Saffron" in r.get_data(as_text=True)
    with second.app_context():
        assert Item.query.filter_by(normalized_name="saffron").count() == 1
        db.engine.dispose()
