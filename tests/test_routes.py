"""Integration tests for the Flask routes in app.py.

Every test checks two things:
1. the HTTP response (HTMX partial, or redirect + flash message without HTMX)
2. what actually ended up in the database.

Fixtures (`app`, `client`, `csrf_app`, `htmx_headers`) come from conftest.py
and use a fresh temporary SQLite database per test.
"""

import os
import re

import pytest

import services
from models import (
    TRIP_ACTIVE,
    TRIP_COMPLETED,
    Item,
    PurchaseHistory,
    Trip,
    TripItem,
    db,
)



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def fresh():
    """Forget cached objects so the next query reads the real database."""
    db.session.expire_all()


def count(model):
    fresh()
    return db.session.query(model).count()


def item_named(name):
    fresh()
    return services.find_item_by_name(name)


def make_staple(name):
    item, _ = services.add_item(name, as_staple=True, add_to_trip=False)
    return item.id


def make_trip_item(name, as_staple=False):
    item, _ = services.add_item(name, as_staple=as_staple, add_to_trip=True)
    return services.find_trip_item(services.get_active_trip(), item).id


def flashed(client):
    """The flash messages waiting in the client's session."""
    with client.session_transaction() as session:
        return session.get("_flashes", [])


# ---------------------------------------------------------------------------
# GET pages
# ---------------------------------------------------------------------------


class TestPages:
    def test_home_redirects_to_pantry(self, client):
        response = client.get("/")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/pantry")

    def test_pantry_page_empty(self, client):
        response = client.get("/pantry")
        assert response.status_code == 200
        assert b"No staples yet" in response.data

    def test_trip_page_empty(self, client):
        response = client.get("/trip")
        assert response.status_code == 200
        assert b"Your trip is empty" in response.data
        assert b"Finish trip" not in response.data

    def test_pantry_shows_on_trip_status(self, client):
        """A staple already on the trip shows 'On trip', not 'Running low'."""
        make_staple("Apples")
        make_trip_item("Bread", as_staple=True)
        html = client.get("/pantry").get_data(as_text=True)
        assert "On trip" in html
        assert html.count("Running low") == 1  # only Apples has the button

    def test_unknown_page_is_friendly_404(self, client):
        response = client.get("/does-not-exist")
        assert response.status_code == 404
        assert b"That page doesn" in response.data
        assert b"Traceback" not in response.data

    def test_get_on_post_route_is_405(self, client):
        response = client.get("/items")
        assert response.status_code == 405
        assert b"Traceback" not in response.data


# ---------------------------------------------------------------------------
# POST /items
# ---------------------------------------------------------------------------


class TestAddItemRoute:
    def test_pantry_staple_htmx(self, client, htmx_headers):
        """HTMX: returns the Pantry partial; item saved to pantry, not trip."""
        response = client.post("/items", data={"name": " Milk ", "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'id="page-content"' in html
        assert "<html" not in html  # partial, not a full page
        assert "Added Milk to your pantry." in html
        milk = item_named("milk")
        assert milk.display_name == "Milk"
        assert milk.is_staple is True
        assert count(TripItem) == 0
        assert count(Trip) == 0

    def test_pantry_staple_without_htmx_redirects_with_flash(self, client):
        """No HTMX: redirect back to Pantry with a success flash."""
        response = client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"})
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/pantry")
        assert ("success", "Added Milk to your pantry.") in flashed(client)
        assert item_named("milk").is_staple is True

    def test_flash_shown_after_redirect(self, client):
        client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"})
        html = client.get("/pantry").get_data(as_text=True)
        assert "Added Milk to your pantry." in html

    def test_pantry_one_off_goes_on_trip(self, client, htmx_headers):
        response = client.post("/items", data={"name": "Candles", "kind": "once", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        candles = item_named("candles")
        assert candles.is_staple is False
        assert count(TripItem) == 1
        assert b"Added Candles to your trip." in response.data

    def test_trip_staple_saved_and_on_trip(self, client, htmx_headers):
        response = client.post("/items", data={"name": "Eggs", "kind": "staple", "page": "trip"},
                               headers=htmx_headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert "Check off Eggs" in html  # trip partial returned
        eggs = item_named("eggs")
        assert eggs.is_staple is True
        assert count(TripItem) == 1

    def test_trip_one_off_trip_only(self, client, htmx_headers):
        client.post("/items", data={"name": "Balloons", "kind": "once", "page": "trip"},
                    headers=htmx_headers)
        balloons = item_named("balloons")
        assert balloons.is_staple is False
        assert count(TripItem) == 1

    def test_trip_without_htmx_redirects_to_trip(self, client):
        response = client.post("/items", data={"name": "Eggs", "kind": "once", "page": "trip"})
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/trip")

    @pytest.mark.parametrize("variant", ["milk", " Milk ", "MILK"])
    def test_duplicate_name_variants(self, client, htmx_headers, variant):
        """Re-adding 'Milk' in any form never creates a second item."""
        client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                    headers=htmx_headers)
        response = client.post("/items", data={"name": variant, "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert b"already in your pantry" in response.data
        assert count(Item) == 1
        assert item_named("milk").display_name == "Milk"

    def test_one_off_does_not_demote_staple(self, client, htmx_headers):
        make_staple("Milk")
        client.post("/items", data={"name": "milk", "kind": "once", "page": "trip"},
                    headers=htmx_headers)
        assert item_named("milk").is_staple is True
        assert count(TripItem) == 1

    @pytest.mark.parametrize("bad", ["", "   ", "x" * 101])
    def test_invalid_name_htmx(self, client, htmx_headers, bad):
        """Invalid names give a friendly error in the partial; nothing saved."""
        response = client.post("/items", data={"name": bad, "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert b'role="alert"' in response.data
        assert count(Item) == 0

    def test_missing_name_field(self, client, htmx_headers):
        response = client.post("/items", data={"kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert b"Please type an item name." in response.data
        assert count(Item) == 0

    def test_invalid_name_without_htmx_flashes_error(self, client):
        response = client.post("/items", data={"name": "  ", "kind": "staple", "page": "pantry"})
        assert response.status_code == 302
        assert ("error", "Please type an item name.") in flashed(client)
        assert count(Item) == 0

    def test_exactly_100_characters_accepted(self, client, htmx_headers):
        client.post("/items", data={"name": "y" * 100, "kind": "staple", "page": "pantry"},
                    headers=htmx_headers)
        assert count(Item) == 1

    def test_unicode_and_emoji(self, client, htmx_headers):
        response = client.post("/items", data={"name": "Jalapeño 🌶️", "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert "Jalapeño 🌶️" in response.get_data(as_text=True)
        assert item_named("jalapeño 🌶️") is not None

    def test_html_in_name_is_escaped(self, client, htmx_headers):
        """A name with HTML tags is shown as text, never as markup."""
        evil = "<script>alert(1)</script>"
        response = client.post("/items", data={"name": evil, "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        html = response.get_data(as_text=True)
        assert evil not in html
        assert "&lt;script&gt;" in html
        page = client.get("/pantry").get_data(as_text=True)
        assert evil not in page

    def test_unknown_page_value_falls_back_to_pantry(self, client):
        response = client.post("/items", data={"name": "Milk", "kind": "staple", "page": "evil"})
        assert response.headers["Location"].endswith("/pantry")
        assert count(TripItem) == 0


# ---------------------------------------------------------------------------
# POST /items/<id>/running-low
# ---------------------------------------------------------------------------


class TestRunningLowRoute:
    def test_running_low_htmx(self, client, htmx_headers):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/running-low", headers=htmx_headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert "Added Milk to your trip." in html
        assert "On trip" in html
        assert count(TripItem) == 1

    def test_running_low_twice_no_duplicate(self, client, htmx_headers):
        item_id = make_staple("Milk")
        client.post(f"/items/{item_id}/running-low", headers=htmx_headers)
        response = client.post(f"/items/{item_id}/running-low", headers=htmx_headers)
        assert b"already on your trip" in response.data
        assert count(TripItem) == 1

    def test_running_low_without_htmx(self, client):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/running-low")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/pantry")
        assert ("success", "Added Milk to your trip.") in flashed(client)
        assert count(TripItem) == 1

    def test_running_low_unknown_item(self, client, htmx_headers):
        response = client.post("/items/9999/running-low", headers=htmx_headers)
        assert response.status_code == 200
        assert b"That item no longer exists." in response.data
        assert count(Trip) == 0


# ---------------------------------------------------------------------------
# POST /items/<id>/edit and /remove
# ---------------------------------------------------------------------------


class TestEditAndRemoveStapleRoutes:
    def test_edit_htmx(self, client, htmx_headers):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/edit",
                               data={"name": " Whole Milk ", "category": "Dairy"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert b"Saved Whole Milk." in response.data
        fresh()
        item = db.session.get(Item, item_id)
        assert (item.display_name, item.normalized_name, item.category) == (
            "Whole Milk", "whole milk", "Dairy")

    def test_edit_duplicate_name_refused(self, client, htmx_headers):
        make_staple("Milk")
        bread_id = make_staple("Bread")
        response = client.post(f"/items/{bread_id}/edit",
                               data={"name": "milk", "category": "Bakery"},
                               headers=htmx_headers)
        assert b"You already have an item called Milk." in response.data
        fresh()
        assert db.session.get(Item, bread_id).display_name == "Bread"

    def test_edit_bad_category_refused(self, client, htmx_headers):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/edit",
                               data={"name": "Milk", "category": "<b>Nope</b>"},
                               headers=htmx_headers)
        assert b"Please pick a category" in response.data
        fresh()
        assert db.session.get(Item, item_id).category == "Dairy"  # Corrected in Stage 4: new items now get a guessed category (spec: "Assign every item a default category"); before Stage 4 this was "Other".

    def test_edit_without_htmx(self, client):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/edit", data={"name": "Milk", "category": "Dairy"})
        assert response.status_code == 302
        assert ("success", "Saved Milk.") in flashed(client)

    def test_remove_staple_htmx(self, client, htmx_headers):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/remove", headers=htmx_headers)
        assert response.status_code == 200
        assert b"Removed Milk from your pantry." in response.data
        assert b"No staples yet" in response.data
        fresh()
        item = db.session.get(Item, item_id)
        assert item is not None and item.is_staple is False

    def test_remove_staple_unknown(self, client):
        response = client.post("/items/9999/remove")
        assert response.status_code == 302
        assert ("error", "That item no longer exists.") in flashed(client)

    def test_remove_staple_keeps_purchase_history(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk", as_staple=True)
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        item_id = item_named("milk").id
        client.post(f"/items/{item_id}/remove", headers=htmx_headers)
        assert count(PurchaseHistory) == 1


# ---------------------------------------------------------------------------
# Trip item routes: check / undo / remove
# ---------------------------------------------------------------------------


class TestTripItemRoutes:
    def test_check_htmx(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        response = client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert "Got Milk." in html
        assert "In the cart" in html
        fresh()
        assert db.session.get(TripItem, trip_item_id).is_checked is True
        assert count(PurchaseHistory) == 1

    def test_double_check_one_purchase(self, client, htmx_headers):
        """Double-tapping check-off gives one purchase record."""
        trip_item_id = make_trip_item("Milk")
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        response = client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        assert response.status_code == 200
        assert count(PurchaseHistory) == 1

    def test_check_without_htmx(self, client):
        trip_item_id = make_trip_item("Milk")
        response = client.post(f"/trip-items/{trip_item_id}/check")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/trip")
        assert ("success", "Got Milk.") in flashed(client)
        assert count(PurchaseHistory) == 1

    def test_checked_staple_shows_bought_in_pantry(self, client, htmx_headers):
        make_staple("Milk")
        trip_item_id = make_trip_item("Milk")
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        html = client.get("/pantry").get_data(as_text=True)
        assert "Bought" in html

    def test_undo_htmx(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        response = client.post(f"/trip-items/{trip_item_id}/undo", headers=htmx_headers)
        assert response.status_code == 200
        assert b"Milk is back on your list." in response.data
        fresh()
        assert db.session.get(TripItem, trip_item_id).is_checked is False
        assert count(PurchaseHistory) == 0

    def test_undo_without_htmx(self, client):
        trip_item_id = make_trip_item("Milk")
        client.post(f"/trip-items/{trip_item_id}/check")
        response = client.post(f"/trip-items/{trip_item_id}/undo")
        assert response.status_code == 302
        assert ("success", "Milk is back on your list.") in flashed(client)
        assert count(PurchaseHistory) == 0

    def test_remove_unchecked_htmx(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        response = client.post(f"/trip-items/{trip_item_id}/remove", headers=htmx_headers)
        assert response.status_code == 200
        assert b"Removed Milk from this trip." in response.data
        assert count(TripItem) == 0
        assert count(Item) == 1

    def test_remove_checked_refused(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        response = client.post(f"/trip-items/{trip_item_id}/remove", headers=htmx_headers)
        assert response.status_code == 200
        assert b"Undo the check-off first" in response.data
        assert count(TripItem) == 1
        assert count(PurchaseHistory) == 1

    @pytest.mark.parametrize("action", ["check", "undo", "remove"])
    def test_unknown_trip_item(self, client, htmx_headers, action):
        response = client.post(f"/trip-items/9999/{action}", headers=htmx_headers)
        assert response.status_code == 200
        assert b"That item is no longer on your trip." in response.data

    @pytest.mark.parametrize("action", ["check", "undo", "remove"])
    def test_finished_trip_items_locked(self, client, htmx_headers, action):
        """Items on a finished trip can't be checked, undone or removed."""
        trip_item_id = make_trip_item("Milk")
        trip_id = services.get_active_trip().id
        client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        response = client.post(f"/trip-items/{trip_item_id}/{action}", headers=htmx_headers)
        assert response.status_code == 200
        assert b"That trip is already finished." in response.data
        assert count(PurchaseHistory) == 0
        assert count(TripItem) == 1


# ---------------------------------------------------------------------------
# POST /trips/<id>/finish
# ---------------------------------------------------------------------------


class TestFinishTripRoute:
    def test_finish_with_carry_over(self, client, htmx_headers):
        bought_id = make_trip_item("Milk")
        make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        client.post(f"/trip-items/{bought_id}/check", headers=htmx_headers)

        response = client.post(f"/trips/{trip_id}/finish", data={"carry_over": "1"},
                               headers=htmx_headers)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert "Trip finished. You bought 1 item. 1 carried to your next trip." in html
        fresh()
        assert db.session.get(Trip, trip_id).status == TRIP_COMPLETED
        active = Trip.query.filter_by(status=TRIP_ACTIVE).all()
        assert len(active) == 1
        assert [ti.item.display_name for ti in active[0].trip_items] == ["Bread"]
        assert count(PurchaseHistory) == 1

    def test_finish_without_carry_over(self, client, htmx_headers):
        """Unchecked checkbox (no carry_over field): nothing carried."""
        make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        response = client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        assert response.status_code == 200
        assert b"Your trip is empty" in response.data
        fresh()
        assert Trip.query.filter_by(status=TRIP_ACTIVE).count() == 0
        assert db.session.get(Trip, trip_id).status == TRIP_COMPLETED

    def test_finish_twice(self, client, htmx_headers):
        """A repeated finish request doesn't crash or start extra trips."""
        make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        client.post(f"/trips/{trip_id}/finish", data={"carry_over": "1"}, headers=htmx_headers)
        trips_before = count(Trip)
        response = client.post(f"/trips/{trip_id}/finish", data={"carry_over": "1"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert b"already finished" in response.data
        assert count(Trip) == trips_before
        fresh()
        assert Trip.query.filter_by(status=TRIP_ACTIVE).count() == 1

    def test_finish_empty_trip(self, client, htmx_headers):
        trip_item_id = make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        client.post(f"/trip-items/{trip_item_id}/remove", headers=htmx_headers)
        response = client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        assert response.status_code == 200
        assert count(PurchaseHistory) == 0
        fresh()
        assert db.session.get(Trip, trip_id).status == TRIP_COMPLETED

    def test_finish_unknown_trip(self, client, htmx_headers):
        response = client.post("/trips/9999/finish", headers=htmx_headers)
        assert response.status_code == 200
        assert b"That trip doesn" in response.data

    def test_finish_without_htmx(self, client):
        make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        response = client.post(f"/trips/{trip_id}/finish")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/trip")
        messages = [text for category, text in flashed(client) if category == "success"]
        assert any(text.startswith("Trip finished.") for text in messages)

    def test_one_off_gone_from_trip_after_finish(self, client, htmx_headers):
        """One-offs leave the active list but stay as Items with history."""
        trip_item_id = make_trip_item("Candles")
        trip_id = services.get_active_trip().id
        client.post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        trip_html = client.get("/trip").get_data(as_text=True)
        pantry_html = client.get("/pantry").get_data(as_text=True)
        assert "Candles" not in trip_html
        assert "Candles" not in pantry_html
        assert item_named("candles") is not None
        assert count(PurchaseHistory) == 1


# ---------------------------------------------------------------------------
# CSRF (uses the csrf_app fixture, where protection is ON)
# ---------------------------------------------------------------------------


@pytest.fixture
def csrf_client(csrf_app):
    return csrf_app.test_client()


def get_csrf_token(client, path="/pantry"):
    """GET a page and pull the CSRF token out of its HTML."""
    html = client.get(path).get_data(as_text=True)
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "No CSRF token found on the page"
    return match.group(1)


class TestCsrf:
    def test_post_without_token_rejected(self, csrf_client, htmx_headers):
        response = csrf_client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                                    headers=htmx_headers)
        assert response.status_code == 400
        assert b"Please reload and try again" in response.data
        assert count(Item) == 0

    def test_post_with_wrong_token_rejected(self, csrf_client, htmx_headers):
        get_csrf_token(csrf_client)
        headers = dict(htmx_headers, **{"X-CSRFToken": "not-a-real-token"})
        response = csrf_client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                                    headers=headers)
        assert response.status_code == 400
        assert count(Item) == 0

    def test_running_low_without_token_rejected(self, csrf_client, csrf_app):
        item_id = make_staple("Milk")
        response = csrf_client.post(f"/items/{item_id}/running-low")
        assert response.status_code == 400
        assert count(TripItem) == 0

    def test_finish_without_token_rejected(self, csrf_client):
        make_trip_item("Bread")
        trip_id = services.get_active_trip().id
        response = csrf_client.post(f"/trips/{trip_id}/finish")
        assert response.status_code == 400
        fresh()
        assert db.session.get(Trip, trip_id).status == TRIP_ACTIVE

    def test_post_with_header_token_accepted(self, csrf_client, htmx_headers):
        """HTMX sends the token in the X-CSRFToken header; that works."""
        token = get_csrf_token(csrf_client)
        headers = dict(htmx_headers, **{"X-CSRFToken": token})
        response = csrf_client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                                    headers=headers)
        assert response.status_code == 200
        assert item_named("milk") is not None

    def test_post_with_form_token_accepted(self, csrf_client):
        """Without JavaScript, the hidden form field token works too."""
        token = get_csrf_token(csrf_client)
        response = csrf_client.post("/items", data={"name": "Milk", "kind": "staple",
                                                    "page": "pantry", "csrf_token": token})
        assert response.status_code == 302
        assert item_named("milk") is not None

    def test_hx_headers_attribute_contains_token(self, csrf_client):
        """The page body carries hx-headers with the X-CSRFToken for HTMX."""
        html = csrf_client.get("/pantry").get_data(as_text=True)
        assert re.search(r'hx-headers=\'\{"X-CSRFToken": "[^"]+"\}\'', html)


# ---------------------------------------------------------------------------
# Regression tests added while fixing Stage 1 review findings
# ---------------------------------------------------------------------------


def test_database_lives_next_to_app_py_whatever_the_working_folder(tmp_path, monkeypatch):
    """Bug: starting the app from another folder created a second, empty database."""
    import os

    import app as app_module

    monkeypatch.chdir(tmp_path)  # Pretend we started the app from somewhere else.
    flask_app = app_module.create_app(
        {"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/t.db", "SECRET_KEY": "x"}
    )
    project_dir = os.path.dirname(os.path.abspath(app_module.__file__))
    assert flask_app.instance_path == os.path.join(project_dir, "instance")


def test_htmx_csrf_failure_asks_browser_to_reload(csrf_app):
    """Bug: HTMX ignores 400 responses, so a stale page's taps silently did nothing."""
    client = csrf_app.test_client()
    response = client.post("/items", data={"name": "Milk"}, headers={"HX-Request": "true"})
    assert response.status_code == 400
    assert response.headers.get("HX-Refresh") == "true"
    # The reloaded page shows the explanation.
    assert b"out of date" in client.get("/pantry").data


def test_production_refuses_placeholder_secret_key(monkeypatch, tmp_path):
    """The example key from .env.example must never run in production."""
    from app import create_app

    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(RuntimeError):
        create_app({"SECRET_KEY": "change-me", "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/p.db"})


def test_test_config_wins_over_production_env(monkeypatch, tmp_path):
    """A developer's APP_ENV=production must not break the test suite."""
    from app import create_app

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    flask_app = create_app({"SECRET_KEY": "x" * 40, "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/p.db"})
    assert flask_app.config["SESSION_COOKIE_SECURE"] is True


def test_purchase_history_cannot_be_deleted_with_its_item(app):
    """Deleting an item that has purchases is refused by the database."""
    import sqlalchemy

    from models import Item, db
    from services import add_item, check_off, get_trip_lists

    add_item("Milk", as_staple=True, add_to_trip=True)
    _, to_buy, _ = get_trip_lists()
    check_off(to_buy[0].id)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        db.session.execute(sqlalchemy.text("DELETE FROM item"))
        db.session.commit()
    db.session.rollback()
    assert Item.query.count() == 1


# ===========================================================================
# Stage 2 tests (autocomplete, add bar, progress, groups, toasts)
# ===========================================================================

import html as html_lib  # noqa: E402
import json  # noqa: E402


def make_one_off(name):
    item, _ = services.add_item(name, as_staple=False, add_to_trip=False)
    return item.id


def set_category(name, category):
    item = item_named(name)
    item.category = category
    db.session.commit()


def suggest(client, typed_text):
    return client.get("/items/suggest", query_string={"name": typed_text})


def suggestion_hx_vals(page_html):
    """The JSON in each suggestion button's hx-vals attribute, parsed."""
    raw_values = re.findall(r"hx-vals='([^']*)'", page_html)
    return [json.loads(html_lib.unescape(raw)) for raw in raw_values]


def all_tags(page_html):
    """Every start tag as (tag name, [(attribute, value), ...]), parsed the
    way a browser would, so we can see if a name broke out of its attribute."""
    from html.parser import HTMLParser

    class Collector(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, attrs))

    collector = Collector()
    collector.feed(page_html)
    return collector.tags


def group_headers(page_html):
    """The text of every <h2> on the Trip screen, e.g. ['Produce · 2', 'In the cart']."""
    headers = re.findall(r"<h2[^>]*>(.*?)</h2>", page_html, flags=re.S)
    return [" ".join(re.sub(r"<[^>]+>", "", h).split()) for h in headers]


def group_names(page_html):
    """Just the category names of the Trip groups (without the counts)."""
    return [h.split(" · ")[0] for h in group_headers(page_html) if " · " in h]


class TestSuggestRoute:
    def test_returns_html_partial(self, client):
        make_staple("Milk")
        response = suggest(client, "mi")
        assert response.status_code == 200
        assert response.mimetype == "text/html"
        page_html = response.get_data(as_text=True)
        assert "<html" not in page_html
        assert "Milk" in page_html
        assert 'aria-label="Suggestions"' in page_html

    def test_empty_text_returns_nothing_visible(self, client):
        make_staple("Milk")
        for typed in ["", "   "]:
            response = suggest(client, typed)
            assert response.status_code == 200
            assert "Milk" not in response.get_data(as_text=True)
            assert "<li" not in response.get_data(as_text=True)

    def test_missing_name_parameter_is_fine(self, client):
        make_staple("Milk")
        response = client.get("/items/suggest")
        assert response.status_code == 200
        assert "<li" not in response.get_data(as_text=True)

    def test_no_match_returns_no_list(self, client):
        make_staple("Milk")
        assert "<li" not in suggest(client, "zzz").get_data(as_text=True)

    def test_prefix_matches_listed_first(self, client):
        make_staple("Hummus")
        make_staple("Salami")
        make_staple("Milk")
        page_html = suggest(client, "mi").get_data(as_text=True)
        assert page_html.index("Milk") < page_html.index("Salami")

    def test_at_most_six_buttons(self, client):
        for number in range(9):
            make_staple(f"Tea {number}")
        page_html = suggest(client, "tea").get_data(as_text=True)
        assert page_html.count("<li") == 6
        assert len(suggestion_hx_vals(page_html)) == 6

    def test_suggestion_button_posts_name_to_add_item(self, client):
        make_staple("Oat Milk")
        page_html = suggest(client, "oat").get_data(as_text=True)
        assert 'hx-post="/items"' in page_html
        assert suggestion_hx_vals(page_html) == [{"name": "Oat Milk"}]

    def test_status_labels(self, client):
        make_staple("Milk")              # staple, not on trip
        make_one_off("Mints")            # used before
        make_trip_item("Millet", as_staple=True)       # on trip
        bought_id = make_trip_item("Mild Salsa")       # bought
        services.check_off(bought_id)
        page_html = suggest(client, "mi").get_data(as_text=True)
        assert "Staple" in page_html
        assert "Used before" in page_html
        assert "On trip" in page_html
        assert "Bought" in page_html

    def test_malicious_name_is_escaped_in_text(self, client):
        evil = "<script>alert(1)</script>"
        make_staple(evil)
        page_html = suggest(client, "<scr").get_data(as_text=True)
        assert "<script>" not in page_html
        assert "&lt;script&gt;" in page_html

    @pytest.mark.parametrize("evil", [
        "x' onmouseover='alert(1)",
        'x" onclick="alert(1)',
        "</li><img src=x onerror=alert(1)>",
        "a & b ' \" < > \\ end",
        "Tom's \"Best\" <Jam>",
    ])
    def test_malicious_name_cannot_break_out_of_hx_vals(self, client, evil):
        """The name sits in a single-quoted attribute as JSON. Quotes or
        brackets in it must not end the attribute, and HTMX must get back
        exactly the name that was saved."""
        make_staple(evil)
        page_html = suggest(client, evil[:3]).get_data(as_text=True)
        tags = all_tags(page_html)
        assert "img" not in [tag for tag, _ in tags]
        attribute_names = [name for _, attrs in tags for name, _ in attrs]
        assert not [name for name in attribute_names if name.startswith("on")]
        # The browser would hand HTMX exactly this attribute value:
        button_attrs = [dict(attrs) for tag, attrs in tags if tag == "button"]
        assert [json.loads(attrs["hx-vals"]) for attrs in button_attrs] == [{"name": evil}]
        values = suggestion_hx_vals(page_html)
        assert values == [{"name": evil}]

    def test_get_needs_no_csrf_token(self, csrf_app):
        services.add_item("Milk", as_staple=True, add_to_trip=False)
        response = csrf_app.test_client().get(
            "/items/suggest", query_string={"name": "mi"}, headers={"HX-Request": "true"}
        )
        assert response.status_code == 200
        assert "Milk" in response.get_data(as_text=True)

    def test_suggest_changes_nothing_in_the_database(self, client, htmx_headers):
        make_staple("Milk")
        suggest(client, "brand new thing")
        client.get("/items/suggest", query_string={"name": "milk"}, headers=htmx_headers)
        assert count(Item) == 1
        assert count(Trip) == 0
        assert count(TripItem) == 0

    def test_post_is_not_allowed(self, client):
        response = client.post("/items/suggest", data={"name": "mi"})
        assert response.status_code == 405


class TestAddItemHtmxHeaders:
    def test_success_sends_item_added_trigger(self, client, htmx_headers):
        response = client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.status_code == 200
        assert response.headers.get("HX-Trigger") == "item-added"

    def test_existing_item_still_counts_as_added(self, client, htmx_headers):
        """Re-adding an existing item is not an error: the box should clear."""
        make_staple("Milk")
        response = client.post("/items", data={"name": "milk", "kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert response.headers.get("HX-Trigger") == "item-added"

    @pytest.mark.parametrize("bad_name", ["", "   ", "x" * 101])
    def test_validation_error_does_not_send_trigger(self, client, htmx_headers, bad_name):
        for page in ["pantry", "trip"]:
            response = client.post("/items", data={"name": bad_name, "kind": "once", "page": page},
                                   headers=htmx_headers)
            assert response.status_code == 200
            assert "HX-Trigger" not in response.headers
            assert 'role="alert"' in response.get_data(as_text=True)
        assert count(Item) == 0

    def test_missing_name_does_not_send_trigger(self, client, htmx_headers):
        response = client.post("/items", data={"kind": "staple", "page": "pantry"},
                               headers=htmx_headers)
        assert "HX-Trigger" not in response.headers
        assert count(Item) == 0

    @pytest.mark.parametrize("page", ["pantry", "trip"])
    def test_list_responses_retarget_whole_list(self, client, htmx_headers, page):
        response = client.post("/items", data={"name": "Milk", "kind": "once", "page": page},
                               headers=htmx_headers)
        assert response.headers.get("HX-Retarget") == "#page-content"
        assert response.headers.get("HX-Reswap") == "outerHTML"
        assert 'id="page-content"' in response.get_data(as_text=True)

    def test_error_responses_also_retarget_whole_list(self, client, htmx_headers):
        response = client.post("/items", data={"name": " ", "kind": "once", "page": "trip"},
                               headers=htmx_headers)
        assert response.headers.get("HX-Retarget") == "#page-content"
        assert response.headers.get("HX-Reswap") == "outerHTML"

    def test_trip_actions_retarget_whole_list(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        for path in [f"/trip-items/{trip_item_id}/check", f"/trip-items/{trip_item_id}/undo",
                     f"/trip-items/{trip_item_id}/remove"]:
            response = client.post(path, headers=htmx_headers)
            assert response.status_code == 200
            assert response.headers.get("HX-Retarget") == "#page-content"
            assert response.headers.get("HX-Reswap") == "outerHTML"

    def test_pantry_actions_retarget_whole_list(self, client, htmx_headers):
        item_id = make_staple("Milk")
        response = client.post(f"/items/{item_id}/running-low", headers=htmx_headers)
        assert response.headers.get("HX-Retarget") == "#page-content"
        assert response.headers.get("HX-Reswap") == "outerHTML"

    def test_without_htmx_no_htmx_headers(self, client):
        response = client.post("/items", data={"name": "Milk", "kind": "staple", "page": "pantry"})
        assert response.status_code == 302
        assert "HX-Retarget" not in response.headers


class TestTappingASuggestion:
    """A suggestion tap posts {name: <display name>} plus the add bar's own
    fields (page, kind). It must reuse the item, never duplicate it."""

    def tap(self, client, htmx_headers, name, kind, page):
        return client.post("/items", data={"name": name, "kind": kind, "page": page},
                           headers=htmx_headers)

    def test_once_from_trip_for_past_one_off_puts_it_back_on_trip(self, client, htmx_headers):
        trip_item_id = make_trip_item("Birthday Candles")
        trip_id = db.session.get(TripItem, trip_item_id).trip_id
        services.finish_trip(trip_id, carry_over_unchecked=False)
        name = suggestion_hx_vals(suggest(client, "cand").get_data(as_text=True))[0]["name"]

        response = self.tap(client, htmx_headers, name, "once", "trip")

        assert response.headers.get("HX-Trigger") == "item-added"
        assert count(Item) == 1
        candles = item_named("Birthday Candles")
        assert candles.is_staple is False
        active = services.get_active_trip()
        assert [ti.item_id for ti in active.trip_items] == [candles.id]

    def test_staple_from_trip_promotes_one_off_and_adds_to_trip(self, client, htmx_headers):
        make_one_off("Mints")
        self.tap(client, htmx_headers, "Mints", "staple", "trip")
        mints = item_named("Mints")
        assert count(Item) == 1
        assert mints.is_staple is True
        assert count(TripItem) == 1

    def test_once_from_trip_never_demotes_a_staple(self, client, htmx_headers):
        make_staple("Milk")
        self.tap(client, htmx_headers, "Milk", "once", "trip")
        assert item_named("Milk").is_staple is True
        assert count(Item) == 1
        assert count(TripItem) == 1

    def test_staple_from_pantry_promotes_but_does_not_add_to_trip(self, client, htmx_headers):
        make_one_off("Mints")
        response = self.tap(client, htmx_headers, "Mints", "staple", "pantry")
        assert item_named("Mints").is_staple is True
        assert count(TripItem) == 0
        assert "Mints is now a staple." in response.get_data(as_text=True)

    def test_once_from_pantry_puts_existing_staple_on_trip(self, client, htmx_headers):
        make_staple("Milk")
        self.tap(client, htmx_headers, "Milk", "once", "pantry")
        assert item_named("Milk").is_staple is True
        assert count(Item) == 1
        assert count(TripItem) == 1

    def test_tapping_twice_creates_no_duplicates(self, client, htmx_headers):
        make_staple("Milk")
        first = self.tap(client, htmx_headers, "Milk", "once", "trip")
        second = self.tap(client, htmx_headers, "Milk", "once", "trip")
        assert count(Item) == 1
        assert count(TripItem) == 1
        assert "Milk is already on your trip." in second.get_data(as_text=True)
        assert first.headers.get("HX-Trigger") == "item-added"

    def test_tapping_an_already_bought_item(self, client, htmx_headers):
        trip_item_id = make_trip_item("Milk")
        services.check_off(trip_item_id)
        response = self.tap(client, htmx_headers, "Milk", "once", "trip")
        assert count(TripItem) == 1
        assert count(PurchaseHistory) == 1
        assert "You already bought Milk on this trip." in response.get_data(as_text=True)

    def test_suggestion_tap_is_still_validated(self, client, htmx_headers):
        """A forged 'suggestion' with a too-long name is refused like typing."""
        response = self.tap(client, htmx_headers, "x" * 101, "once", "trip")
        assert count(Item) == 0
        assert "HX-Trigger" not in response.headers
        assert "too long" in response.get_data(as_text=True)

    def test_suggestion_tap_needs_csrf(self, csrf_app):
        """POSTs from suggestions are protected like every other POST."""
        services.add_item("Milk", as_staple=True, add_to_trip=False)
        response = csrf_app.test_client().post(
            "/items", data={"name": "Milk", "kind": "once", "page": "trip"},
            headers={"HX-Request": "true"},
        )
        assert response.status_code == 400
        assert count(TripItem) == 0


class TestTripProgressDisplay:
    def test_no_progress_on_empty_trip(self, client):
        page_html = client.get("/trip").get_data(as_text=True)
        assert " done" not in page_html.replace("you're done", "")
        assert 'aria-label="Trip progress"' not in page_html

    def test_progress_text_matches_counts(self, client):
        ids = [make_trip_item(name) for name in ["Apples", "Bread", "Cheese"]]
        services.check_off(ids[0])
        page_html = client.get("/trip").get_data(as_text=True)
        assert "1 of 3 done" in page_html
        assert 'aria-valuenow="1"' in page_html
        assert 'aria-valuemax="3"' in page_html
        assert 'aria-valuemin="0"' in page_html
        assert 'aria-valuetext="1 of 3 done"' in page_html
        assert "width: 33%" in page_html

    def test_progress_updates_in_htmx_response(self, client, htmx_headers):
        first = make_trip_item("Apples")
        make_trip_item("Bread")
        page_html = client.post(f"/trip-items/{first}/check", headers=htmx_headers).get_data(as_text=True)
        assert "1 of 2 done" in page_html
        assert 'aria-valuenow="1"' in page_html
        page_html = client.post(f"/trip-items/{first}/undo", headers=htmx_headers).get_data(as_text=True)
        assert "0 of 2 done" in page_html
        assert 'aria-valuenow="0"' in page_html

    def test_progress_after_removing_item(self, client, htmx_headers):
        first = make_trip_item("Apples")
        second = make_trip_item("Bread")
        services.check_off(first)
        page_html = client.post(f"/trip-items/{second}/remove", headers=htmx_headers).get_data(as_text=True)
        assert "1 of 1 done" in page_html

    def test_adding_from_trip_updates_total(self, client, htmx_headers):
        make_trip_item("Apples")
        page_html = client.post("/items", data={"name": "Bread", "kind": "once", "page": "trip"},
                                headers=htmx_headers).get_data(as_text=True)
        assert "0 of 2 done" in page_html

    def test_all_done_progress(self, client):
        for name in ["Apples", "Bread"]:
            services.check_off(make_trip_item(name))
        page_html = client.get("/trip").get_data(as_text=True)
        assert "2 of 2 done" in page_html
        assert "width: 100%" in page_html

    def test_progress_ignores_finished_trips(self, client):
        old = make_trip_item("Apples")
        services.check_off(old)
        services.finish_trip(db.session.get(TripItem, old).trip_id)
        make_trip_item("Bread")
        page_html = client.get("/trip").get_data(as_text=True)
        assert "0 of 1 done" in page_html


class TestTripGroups:
    def test_groups_in_default_order(self, client):
        for name, category in [("Soap", "Household"), ("Milk", "Dairy"), ("Odd Thing", "Other"),
                               ("Apples", "Produce"), ("Chips", "Snacks"), ("Bread", "Bakery"),
                               ("Shampoo", "Personal Care"), ("Peas", "Frozen"),
                               ("Rice", "Pantry"), ("Chicken", "Meat"), ("Cola", "Drinks")]:
            make_trip_item(name)
            set_category(name, category)
        page_html = client.get("/trip").get_data(as_text=True)
        assert group_names(page_html) == [
            "Produce", "Dairy", "Meat", "Frozen", "Bakery", "Pantry",
            "Snacks", "Drinks", "Household", "Personal Care", "Other",
        ]

    def test_empty_groups_hidden_and_counts_shown(self, client):
        for name, category in [("Milk", "Dairy"), ("Cheese", "Dairy"), ("Apples", "Produce")]:
            make_trip_item(name)
            set_category(name, category)
        page_html = client.get("/trip").get_data(as_text=True)
        assert group_headers(page_html) == ["Produce · 1", "Dairy · 2"]

    def test_items_appear_under_their_group(self, client):
        for name, category in [("Milk", "Dairy"), ("Apples", "Produce")]:
            make_trip_item(name)
            set_category(name, category)
        page_html = client.get("/trip").get_data(as_text=True)
        produce_at = page_html.index("Produce <span")
        dairy_at = page_html.index("Dairy <span")
        assert produce_at < page_html.index("Check off Apples") < dairy_at
        assert dairy_at < page_html.index("Check off Milk")

    def test_new_items_listed_under_other(self, client):
        make_trip_item("Something New")
        assert group_names(client.get("/trip").get_data(as_text=True)) == ["Other"]

    def test_unknown_category_listed_under_other(self, client):
        make_trip_item("Lobster")
        set_category("Lobster", "Seafood")
        page_html = client.get("/trip").get_data(as_text=True)
        assert group_names(page_html) == ["Other"]
        assert "Check off Lobster" in page_html

    def test_group_headers_are_sticky(self, client):
        make_trip_item("Milk")
        page_html = client.get("/trip").get_data(as_text=True)
        headers = re.findall(r"<h2[^>]*>", page_html)
        assert headers and all("sticky" in h and "top-0" in h for h in headers)

    def test_checked_items_leave_their_group(self, client):
        milk = make_trip_item("Milk")
        set_category("Milk", "Dairy")
        services.check_off(milk)
        page_html = client.get("/trip").get_data(as_text=True)
        assert group_names(page_html) == []
        assert "In the cart" in group_headers(page_html)


class TestInTheCart:
    def test_checked_item_moves_to_in_the_cart(self, client, htmx_headers):
        milk = make_trip_item("Milk")
        make_trip_item("Bread")
        page_html = client.post(f"/trip-items/{milk}/check", headers=htmx_headers).get_data(as_text=True)
        cart_at = page_html.index("In the cart")
        assert page_html.index("Check off Bread") < cart_at
        assert "Check off Milk" not in page_html
        assert page_html.index("Bought: </span>Milk") > cart_at
        assert "line-through" in page_html
        assert 'aria-label="Undo Milk"' in page_html

    def test_no_cart_section_before_anything_checked(self, client):
        make_trip_item("Milk")
        assert "In the cart" not in client.get("/trip").get_data(as_text=True)

    def test_undo_moves_item_back(self, client, htmx_headers):
        milk = make_trip_item("Milk")
        client.post(f"/trip-items/{milk}/check", headers=htmx_headers)
        page_html = client.post(f"/trip-items/{milk}/undo", headers=htmx_headers).get_data(as_text=True)
        assert "In the cart" not in page_html
        assert "Check off Milk" in page_html


class TestTripStates:
    def test_empty_state(self, client):
        page_html = client.get("/trip").get_data(as_text=True)
        assert "Your trip is empty." in page_html
        assert "Go to Pantry" in page_html
        assert "Everything" not in page_html

    def test_all_done_state(self, client):
        services.check_off(make_trip_item("Milk"))
        page_html = client.get("/trip").get_data(as_text=True)
        assert "Everything's in the cart" in page_html or "Everything&#39;s in the cart" in page_html
        assert "Your trip is empty." not in page_html
        assert "Finish trip" in page_html
        assert "carry_over" not in page_html  # nothing left to carry

    def test_all_done_state_via_htmx(self, client, htmx_headers):
        milk = make_trip_item("Milk")
        page_html = client.post(f"/trip-items/{milk}/check", headers=htmx_headers).get_data(as_text=True)
        assert "in the cart. Tap Finish trip" in page_html

    def test_not_all_done_while_items_left(self, client):
        services.check_off(make_trip_item("Milk"))
        make_trip_item("Bread")
        page_html = client.get("/trip").get_data(as_text=True)
        assert "Tap Finish trip" not in page_html
        assert "Carry 1 unchecked item to my next trip" in page_html

    def test_back_to_empty_after_finishing(self, client, htmx_headers):
        milk = make_trip_item("Milk")
        services.check_off(milk)
        trip_id = db.session.get(TripItem, milk).trip_id
        page_html = client.post(f"/trips/{trip_id}/finish", headers=htmx_headers).get_data(as_text=True)
        assert "Your trip is empty." in page_html
        assert " of 1 done" not in page_html


class TestToasts:
    def test_success_flash_renders_as_status_toast_on_trip(self, client):
        response = client.post("/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                               follow_redirects=True)
        page_html = response.get_data(as_text=True)
        assert re.search(r'<p role="status" class="toast[^"]*">\s*<span aria-hidden="true">✓</span> '
                         r"Added Milk to your trip\.", page_html)

    def test_error_flash_renders_as_alert_toast_on_pantry(self, client):
        response = client.post("/items", data={"name": "   ", "kind": "staple", "page": "pantry"},
                               follow_redirects=True)
        page_html = response.get_data(as_text=True)
        assert re.search(r'<p role="alert" class="toast[^"]*">\s*<span aria-hidden="true">⚠️</span> '
                         r"Please type an item name\.", page_html)
        assert 'role="status"' not in page_html.replace('role="progressbar"', "")

    def test_flash_shown_once_only(self, client):
        client.post("/items", data={"name": "Milk", "kind": "once", "page": "trip"})
        first = client.get("/trip").get_data(as_text=True)
        second = client.get("/trip").get_data(as_text=True)
        assert "Added Milk to your trip." in first
        assert "Added Milk to your trip." not in second

    def test_htmx_success_message_is_status_toast(self, client, htmx_headers):
        page_html = client.post("/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                                headers=htmx_headers).get_data(as_text=True)
        assert 'role="status"' in page_html
        assert "toast-success" in page_html

    def test_htmx_error_message_is_alert_toast_and_not_auto_fading(self, client, htmx_headers):
        page_html = client.post("/items", data={"name": "", "kind": "once", "page": "trip"},
                                headers=htmx_headers).get_data(as_text=True)
        assert 'role="alert"' in page_html
        assert "toast-success" not in page_html

    def test_message_text_is_escaped(self, client, htmx_headers):
        page_html = client.post("/items", data={"name": "<b>bold</b>", "kind": "once", "page": "trip"},
                                headers=htmx_headers).get_data(as_text=True)
        assert "<b>bold</b>" not in page_html
        assert "&lt;b&gt;bold&lt;/b&gt;" in page_html


class TestHtmxErrorRefresh:
    def test_404_for_htmx_asks_for_refresh(self, client, htmx_headers):
        response = client.post("/does-not-exist", headers=htmx_headers)
        assert response.status_code == 404
        assert response.headers.get("HX-Refresh") == "true"
        assert "Traceback" not in response.get_data(as_text=True)

    def test_405_for_htmx_asks_for_refresh(self, client, htmx_headers):
        response = client.get("/items", headers=htmx_headers)
        assert response.status_code == 405
        assert response.headers.get("HX-Refresh") == "true"

    def test_refreshed_page_shows_the_error_as_alert_toast(self, client, htmx_headers):
        client.post("/does-not-exist", headers=htmx_headers)
        page_html = client.get("/trip").get_data(as_text=True)
        assert 'role="alert"' in page_html
        assert "That page doesn" in page_html

    def test_non_htmx_errors_have_no_refresh_header(self, client):
        response = client.get("/does-not-exist")
        assert response.status_code == 404
        assert "HX-Refresh" not in response.headers

    def test_htmx_server_error_asks_for_refresh(self, app, htmx_headers, monkeypatch):
        """An unexpected crash during an HTMX request reloads the page with a friendly message."""
        app.config["PROPAGATE_EXCEPTIONS"] = False

        def explode(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(services, "get_trip_lists", explode)
        trip_item_id = make_trip_item("Milk")
        response = app.test_client().post(f"/trip-items/{trip_item_id}/check", headers=htmx_headers)
        assert response.status_code == 500
        assert response.headers.get("HX-Refresh") == "true"
        assert "boom" not in response.get_data(as_text=True)
        assert "Traceback" not in response.get_data(as_text=True)

    def test_expected_grocery_errors_stay_inline_without_refresh(self, client, htmx_headers):
        response = client.post("/trip-items/999/check", headers=htmx_headers)
        assert response.status_code == 200
        assert "HX-Refresh" not in response.headers
        assert "no longer on your trip" in response.get_data(as_text=True)


class TestAddBarMarkup:
    def test_add_bar_on_trip_remembers_page_and_has_kind_toggle(self, client):
        page_html = client.get("/trip").get_data(as_text=True)
        assert 'id="add-form"' in page_html
        assert '<input type="hidden" name="page" value="trip">' in page_html
        assert 'value="staple"' in page_html and 'value="once"' in page_html
        assert 'hx-on:item-added=' in page_html
        assert 'hx-get="/items/suggest"' in page_html
        assert 'id="suggestions"' in page_html

    def test_add_bar_is_outside_the_swapped_list(self, client):
        """HTMX replaces #page-content; the add bar must not be inside it,
        otherwise the typed text and toggle would be lost on every swap."""
        page_html = client.get("/trip").get_data(as_text=True)
        list_start = page_html.index('id="page-content"')
        list_end = page_html.index("</section>", list_start)
        assert not (list_start < page_html.index('id="add-form"') < list_end)

    def test_htmx_partial_does_not_include_add_bar(self, client, htmx_headers):
        page_html = client.post("/items", data={"name": "Milk", "kind": "once", "page": "trip"},
                                headers=htmx_headers).get_data(as_text=True)
        assert 'id="add-form"' not in page_html


# ---------------------------------------------------------------------------
# Regression tests added while fixing Stage 2 review findings
# ---------------------------------------------------------------------------


def test_failed_edit_keeps_panel_open_with_typed_name(client, htmx_headers):
    """Bug: an edit error closed the panel and threw away what I typed."""
    services.add_item("Milk", as_staple=True, add_to_trip=False)
    eggs, _ = services.add_item("Eggs", as_staple=True, add_to_trip=False)
    response = client.post(
        f"/items/{eggs.id}/edit", data={"name": " milk ", "category": "Dairy"}, headers=htmx_headers
    )
    html = response.get_data(as_text=True)
    assert "You already have an item called Milk." in html
    # Exactly one panel is open, and it shows what I typed.
    assert html.count(" open>") == 1
    assert 'value=" milk "' in html


def test_htmx_add_also_empties_suggestions(client, htmx_headers):
    """Bug: tapping a suggestion never refreshed the list. Suggestions are now
    emptied by an out-of-band swap in the same response."""
    response = client.post("/items", data={"name": "Milk", "page": "trip"}, headers=htmx_headers)
    assert '<div id="suggestions" hx-swap-oob="innerHTML"></div>' in response.get_data(as_text=True)
    assert response.headers["HX-Trigger"] == "item-added"


def test_failed_add_leaves_suggestions_alone(client, htmx_headers):
    response = client.post("/items", data={"name": "   ", "page": "trip"}, headers=htmx_headers)
    assert "hx-swap-oob" not in response.get_data(as_text=True)


def test_local_secret_key_file_is_private(tmp_path):
    """The generated key file is readable by my user account only."""
    import stat

    from app import load_or_create_local_secret_key

    key = load_or_create_local_secret_key(str(tmp_path))
    mode = stat.S_IMODE(os.stat(tmp_path / "secret_key").st_mode)
    assert mode == 0o600
    assert load_or_create_local_secret_key(str(tmp_path)) == key  # reused, not regenerated


# ---------------------------------------------------------------------------
# Regression tests added while fixing Stage 3 review findings
# ---------------------------------------------------------------------------

import store_finder  # noqa: E402
from conftest import overpass_shop  # noqa: E402
from models import Store  # noqa: E402

HOME = (40.7000, -74.0000)


def test_shop_mapped_under_a_new_osm_id_is_not_listed_twice(app, fake_overpass):
    """Bug: a saved favorite that OpenStreetMap now also maps as a second
    element (node + building) appeared under Favorites AND Near you."""
    favorite = services.save_nearby_store("way/1", "FreshWay", None, None, 40.7010, -74.0000)
    services.toggle_favorite(favorite.id)
    fake_overpass([
        overpass_shop("way", 1, "FreshWay", 40.7010, -74.0000),
        overpass_shop("node", 2, "FreshWay", 40.7009, -74.0000),  # ~11 m away and closer: same shop
    ])
    nearby = store_finder.find_nearby_stores(*HOME)
    lists = services.get_store_picker_lists(nearby)
    assert [store.id for store in lists["favorites"]] == [favorite.id]
    assert lists["nearby"] == []


def test_new_osm_copy_of_saved_shop_reuses_the_saved_store(app, fake_overpass):
    """Choosing the node copy of an already-saved shop must not make a second Store."""
    saved = services.save_nearby_store("way/1", "FreshWay", None, None, 40.7010, -74.0000)
    services.choose_store_for_trip(saved.id)  # now in Recent
    services.choose_store_for_trip(services.add_manual_store("Elsewhere").id)
    fake_overpass([overpass_shop("node", 2, "FreshWay", 40.7011, -74.0000)])
    lists = services.get_store_picker_lists(store_finder.find_nearby_stores(*HOME))
    assert lists["nearby"] == []  # it's already shown under Recent
    assert Store.query.filter_by(name="FreshWay").count() == 1


def test_choose_nearby_does_not_overwrite_a_saved_store(client, htmx_headers):
    """Bug: hidden form fields could rename an existing store and move it to 0,0."""
    saved = services.save_nearby_store("way/1", "FreshWay", "FreshWay", None, 40.7010, -74.0000)
    services.toggle_favorite(saved.id)
    client.post("/stores/choose-nearby", headers=htmx_headers, data={
        "osm_id": "way/1", "name": "Pwned", "chain_name": "Evil", "address": "",
        "latitude": "0", "longitude": "0",
    })
    store = db.session.get(Store, saved.id)
    assert (store.name, store.chain_key, store.latitude) == ("FreshWay", "freshway", 40.7010)


def test_results_beyond_two_km_are_not_shown(app, fake_overpass):
    """Bug: results cached for a search ~100 m away could include stores
    more than 2 km from me, though the page says "within 2 km"."""
    fake_overpass([
        overpass_shop("node", 1, "Inside", 40.7000 + 0.0179, -74.0000),   # ~1,990 m north
        overpass_shop("node", 2, "Outside", 40.7000 + 0.0185, -74.0000),  # ~2,057 m north
    ])
    names = [store["name"] for store in store_finder.find_nearby_stores(*HOME)]
    assert names == ["Inside"]


def test_query_never_uses_scientific_notation(app):
    """Overpass can't read "1e-05", which Python prints for tiny numbers."""
    query = store_finder.build_overpass_query(0.00001, -0.00001)
    assert "e-0" not in query


@pytest.mark.parametrize("meters, expected", [(994, "990 m"), (995, "1.0 km"), (999, "1.0 km"), (1000, "1.0 km")])
def test_format_distance_never_shows_1000_m(meters, expected):
    assert store_finder.format_distance(meters) == expected


def test_seeded_stores_can_be_found_in_the_picker(app):
    """Bug: sample stores were neither favorites nor recent, so they never showed up."""
    import seed

    seed.seed()
    lists = services.get_store_picker_lists()
    assert lists["favorites"] or lists["recent"]


def test_haversine_never_crashes_on_rounding(app):
    """Floating-point rounding can push the formula just past 1.0 for opposite points."""
    for latitude in (0.0, 12.3456789, 45.0, 89.9999):
        store_finder.haversine_meters(latitude, 0.0, -latitude, 180.0)


def test_failed_store_search_does_not_reload_the_page(app, client, htmx_headers, monkeypatch):
    """Bug: a server error during the search sent HX-Refresh. The picker's
    address is /stores?locate=1, so the reload searched again, failed again,
    and so on forever. location.js now shows a Try again message instead."""
    app.config["PROPAGATE_EXCEPTIONS"] = False

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(services, "locate_store", broken)
    response = client.post("/stores/nearby", data={"latitude": "40", "longitude": "-74"}, headers=htmx_headers)
    assert response.status_code == 500
    assert "HX-Refresh" not in response.headers
    assert "boom" not in response.get_data(as_text=True)


def test_picker_script_handles_failed_requests():
    """A dropped connection must not leave "Finding stores…" spinning."""
    script = open(os.path.join(os.path.dirname(store_finder.__file__), "static/js/location.js")).read()
    assert "htmx:sendError" in script and "htmx:responseError" in script


# ---------------------------------------------------------------------------
# Regression tests added while fixing Stage 4 review findings
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta  # noqa: E402

from models import AisleMapping, SectionOrder  # noqa: E402


def _corner_garden():
    import seed

    seed.seed()
    return Store.query.filter_by(name="Corner Garden Grocer").one()


def _shop_once(store, names, start):
    """One trip at `store`: put items on it, check them off in order, finish."""
    services.choose_store_for_trip(store.id, now=start)
    for name in names:
        services.mark_running_low(services.find_item_by_name(name).id)
    _, to_buy, _ = services.get_trip_lists()
    by_name = {ti.item.display_name: ti for ti in to_buy}
    for minute, name in enumerate(names):
        services.check_off(by_name[name].id, now=start + timedelta(minutes=minute))
    services.finish_trip(services.get_active_trip().id, carry_over_unchecked=False, now=start)


def test_full_trip_still_teaches_a_new_order(app):
    """The fix must still learn: walking Back wall before Front, repeatedly,
    eventually puts Back wall first."""
    store = _corner_garden()
    for day in range(6):
        _shop_once(store, ["Milk", "Bananas", "Bread"], datetime(2026, 3, 1 + day, 10))
    assert services.sections_used_at(store.id)[0] == "Back wall"


def test_bought_item_without_a_store_cannot_be_placed_at_a_later_store(app, client, htmx_headers):
    """Bug: an item checked off before any store was chosen could later be
    'placed' at a store it wasn't bought at."""
    services.add_item("Kale", as_staple=False, add_to_trip=True)
    _, to_buy, _ = services.get_trip_lists()
    services.check_off(to_buy[0].id)
    store = services.add_manual_store("Corner Shop")
    services.choose_store_for_trip(store.id)
    client.post(f"/trip-items/{to_buy[0].id}/aisle", data={"aisle_number": "4"}, headers=htmx_headers)
    assert AisleMapping.query.count() == 0


def test_seed_does_not_add_a_case_variant_of_a_learned_section(app):
    """Bug: SectionOrder rows differing only in case ("front" / "Front") could
    both exist, and sorting then used whichever came last."""
    store = Store(name="Corner Garden Grocer", address="7 Elm St, Springfield")
    db.session.add(store)
    db.session.flush()
    db.session.add(SectionOrder(store_id=store.id, section_label="front", walking_position=0.0, observations=1))
    db.session.commit()
    _corner_garden()
    labels = [order.section_label.casefold() for order in SectionOrder.query.filter_by(store_id=store.id)]
    assert labels.count("front") == 1


def test_finish_already_finished_elsewhere_learns_nothing(app):
    """Bug: two finishes at the same moment could both learn the walking order.
    Here another request finishes the trip after this one loaded it."""
    store = _corner_garden()
    services.choose_store_for_trip(store.id)
    services.mark_running_low(services.find_item_by_name("Bread").id)
    trip = services.get_active_trip()
    services.check_off(trip.trip_items[0].id)
    before = {o.section_label: (o.walking_position, o.observations) for o in SectionOrder.query.all()}
    with db.engine.begin() as other_request:
        other_request.exec_driver_sql("UPDATE trip SET status = 'completed' WHERE id = ?", (trip.id,))
    services.finish_trip(trip.id, carry_over_unchecked=False)
    db.session.expire_all()
    after = {o.section_label: (o.walking_position, o.observations) for o in SectionOrder.query.all()}
    assert after == before


@pytest.mark.parametrize("name, category", [
    ("Cookies", "Snacks"), ("Oreo Cookies", "Snacks"), ("Brioches", "Bakery"),
    ("Brownies", "Bakery"), ("Veggies", "Produce"), ("Red peppers", "Produce"),
    ("Hot dog buns", "Bakery"),
])
def test_more_plural_and_phrase_guesses(name, category):
    """Bug: plurals of keywords ending in -ie / -che never matched."""
    assert services.guess_category(name) == category


@pytest.mark.parametrize("typed", ["-5", "5.5", "aisle -1", "10000", "aisle 10000", "1_0"])
def test_junk_aisle_numbers_are_refused_not_saved_as_sections(typed):
    with pytest.raises(services.GroceryError):
        services.parse_location(typed_text=typed)


@pytest.mark.parametrize("raw", ["1_0", "٥", "５"])
def test_aisle_button_value_must_be_plain_digits(raw):
    with pytest.raises(services.GroceryError):
        services.parse_location(aisle_number=raw)


def test_full_width_typed_aisle_is_read_as_a_number():
    assert services.parse_location(typed_text="１２") == (12, None)


# ---------------------------------------------------------------------------
# Regression tests added while fixing Stage 5 review findings
# ---------------------------------------------------------------------------


def test_blank_password_of_spaces_refused_in_production(monkeypatch, tmp_path):
    """Twelve spaces is 12 characters, but it isn't a password."""
    from app import create_app

    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        create_app({"SECRET_KEY": "x" * 40, "APP_PASSWORD": " " * 12,
                    "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/p.db"})


@pytest.mark.parametrize("host, password, allowed", [
    ("127.0.0.1", "", True),           # this computer only: no password needed
    ("localhost", "", True),
    ("0.0.0.0", "", False),            # the whole Wi-Fi could change the list
    ("192.168.1.20", "", False),
    ("0.0.0.0", "correct horse battery", True),
])
def test_sharing_on_the_network_needs_a_password(host, password, allowed):
    from app import check_host_is_safe

    if allowed:
        check_host_is_safe(host, password)
    else:
        with pytest.raises(RuntimeError, match="APP_PASSWORD"):
            check_host_is_safe(host, password)
