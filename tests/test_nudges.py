"""Stage 5 tests: smart nudges ("Probably running low?"), sample history,
and login / production security.

All dates are controlled (today=/now= arguments or explicit purchased_at),
and every app uses a temporary SQLite file.
"""

import html as html_lib
import re
from datetime import date, datetime, timedelta

import pytest
from urllib.parse import parse_qs, urlsplit

import app as app_module
import seed
import services
from app import create_app
from models import Item, PurchaseHistory, TripItem, db, utc_now

TODAY = date(2026, 6, 15)
NOON = datetime(2026, 6, 15, 12, 0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_item(name, is_staple=True):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category="Other", is_staple=is_staple)
    db.session.add(item)
    db.session.commit()
    return item


def buy(item, *moments):
    """Record purchases. Ints are 'days before TODAY at noon'; datetimes are used as-is."""
    for moment in moments:
        if isinstance(moment, int):
            moment = NOON - timedelta(days=moment)
        db.session.add(PurchaseHistory(item_id=item.id, purchased_at=moment))
    db.session.commit()


def staple_bought(name, *days_ago):
    item = make_item(name)
    buy(item, *days_ago)
    return item


def suggestion_names(today=TODAY):
    return [row["item"].display_name for row in services.get_restock_suggestions(today=today)]


def put_on_trip(item):
    services.mark_running_low(item.id)
    trip = services.get_active_trip()
    return TripItem.query.filter_by(trip_id=trip.id, item_id=item.id).one()


def page_text(response):
    """Response HTML, unescaped, with whitespace collapsed."""
    return re.sub(r"\s+", " ", html_lib.unescape(response.get_data(as_text=True)))


def get_csrf_token(client, path):
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).get_data(as_text=True))
    assert match, f"No CSRF token found on {path}"
    return match.group(1)


# ---------------------------------------------------------------------------
# purchase_days_by_item
# ---------------------------------------------------------------------------


class TestPurchaseDaysByItem:
    def test_empty_id_list(self, app):
        assert services.purchase_days_by_item([]) == {}

    def test_item_without_history_gets_empty_list(self, app):
        item = make_item("Milk")
        assert services.purchase_days_by_item([item.id]) == {item.id: []}

    def test_days_are_sorted_and_distinct(self, app):
        item = make_item("Milk")
        buy(item, 3, 10, 3, 17, 10)
        days = services.purchase_days_by_item([item.id])[item.id]
        assert days == [TODAY - timedelta(days=17), TODAY - timedelta(days=10),
                        TODAY - timedelta(days=3)]

    def test_same_day_at_different_times_is_one_day(self, app):
        item = make_item("Milk")
        buy(item, datetime(2026, 6, 1, 0, 0, 1), datetime(2026, 6, 1, 8, 0),
            datetime(2026, 6, 1, 23, 59, 59))
        assert services.purchase_days_by_item([item.id]) == {item.id: [date(2026, 6, 1)]}

    def test_just_before_and_after_midnight_are_two_days(self, app):
        item = make_item("Milk")
        buy(item, datetime(2026, 6, 1, 23, 59), datetime(2026, 6, 2, 0, 1))
        assert services.purchase_days_by_item([item.id])[item.id] == [date(2026, 6, 1), date(2026, 6, 2)]

    def test_only_requested_items_are_returned(self, app):
        milk = staple_bought("Milk", 1, 8)
        eggs = staple_bought("Eggs", 2, 5)
        result = services.purchase_days_by_item([milk.id])
        assert set(result) == {milk.id}
        assert eggs.id not in result


# ---------------------------------------------------------------------------
# average_days_between
# ---------------------------------------------------------------------------


class TestAverageDaysBetween:
    def test_no_days(self):
        assert services.average_days_between([]) is None

    def test_single_day(self):
        assert services.average_days_between([date(2026, 6, 1)]) is None

    def test_two_days(self):
        assert services.average_days_between([date(2026, 6, 1), date(2026, 6, 8)]) == 7

    def test_plain_average_of_gaps(self):
        days = [date(2026, 6, 1), date(2026, 6, 4), date(2026, 6, 14)]  # gaps 3 and 10
        assert services.average_days_between(days) == pytest.approx(6.5)

    def test_average_across_month_boundary(self):
        days = [date(2026, 1, 25), date(2026, 2, 5), date(2026, 3, 1)]  # gaps 11, 24
        assert services.average_days_between(days) == pytest.approx(17.5)


# ---------------------------------------------------------------------------
# restock_estimate
# ---------------------------------------------------------------------------


class TestRestockEstimate:
    def days(self, *days_ago):
        return sorted(TODAY - timedelta(days=d) for d in days_ago)

    def test_no_history(self):
        assert services.restock_estimate([], TODAY) is None

    def test_single_purchase_day(self):
        assert services.restock_estimate(self.days(30), TODAY) is None

    def test_exactly_due(self):
        estimate = services.restock_estimate(self.days(14, 7), TODAY)
        assert estimate == {"usual_days": 7, "days_since_last": 7, "is_due": True}

    def test_one_day_before_due(self):
        estimate = services.restock_estimate(self.days(13, 6), TODAY)
        assert estimate["days_since_last"] == 6
        assert estimate["is_due"] is False

    def test_overdue(self):
        estimate = services.restock_estimate(self.days(16, 9), TODAY)
        assert estimate["is_due"] is True
        assert estimate["days_since_last"] == 9

    def test_fractional_interval_uses_unrounded_average(self):
        # Gaps 7 and 8 -> usual 7.5. 7 days since is NOT due, 8 is.
        assert services.restock_estimate(self.days(22, 15, 7), TODAY)["is_due"] is False
        assert services.restock_estimate(self.days(23, 16, 8), TODAY)["is_due"] is True

    def test_bought_today_is_not_due(self):
        estimate = services.restock_estimate(self.days(7, 0), TODAY)
        assert estimate["days_since_last"] == 0
        assert estimate["is_due"] is False

    def test_future_purchase_is_negative_and_not_due(self):
        days = sorted([TODAY - timedelta(days=14), TODAY - timedelta(days=7), TODAY + timedelta(days=3)])
        estimate = services.restock_estimate(days, TODAY)
        assert estimate["days_since_last"] == -3
        assert estimate["is_due"] is False


# ---------------------------------------------------------------------------
# get_restock_suggestions
# ---------------------------------------------------------------------------


class TestGetRestockSuggestions:
    def test_empty_database(self, app):
        assert services.get_restock_suggestions(today=TODAY) == []

    def test_staple_without_history(self, app):
        make_item("Milk")
        assert services.get_restock_suggestions(today=TODAY) == []

    def test_single_purchase_not_suggested(self, app):
        staple_bought("Milk", 60)
        assert suggestion_names() == []

    def test_two_same_day_purchases_only_history_not_suggested(self, app):
        item = make_item("Milk")
        buy(item, datetime(2026, 5, 1, 9, 0), datetime(2026, 5, 1, 18, 0))
        assert suggestion_names() == []

    def test_same_day_purchases_consolidated_in_interval(self, app):
        # Days 21, 14 (twice), 7 -> gaps 7, 7 -> usual 7 (not 14/3 ~ 4.7).
        item = make_item("Milk")
        buy(item, 21, datetime(2026, 6, 1, 8, 0), datetime(2026, 6, 1, 19, 0), 7)
        [row] = services.get_restock_suggestions(today=TODAY)
        assert row["usual_days"] == 7
        assert row["days_since_last"] == 7

    def test_same_day_duplicates_do_not_make_item_due_early(self, app):
        # Days 10, 5, 5 -> usual 5 if consolidated. 4 days later: not due.
        item = make_item("Milk")
        buy(item, datetime(2026, 6, 1, 12), datetime(2026, 6, 6, 9), datetime(2026, 6, 6, 21))
        assert suggestion_names(today=date(2026, 6, 10)) == []
        assert suggestion_names(today=date(2026, 6, 11)) == ["Milk"]

    def test_exactly_due_is_suggested(self, app):
        staple_bought("Milk", 14, 7)
        assert suggestion_names() == ["Milk"]

    def test_not_yet_due(self, app):
        staple_bought("Milk", 13, 6)
        assert suggestion_names() == []

    def test_future_purchase_does_not_crash_or_suggest(self, app):
        item = make_item("Milk")
        buy(item, 14, 7, NOON + timedelta(days=2))
        assert services.get_restock_suggestions(today=TODAY) == []

    def test_only_future_purchases(self, app):
        item = make_item("Milk")
        buy(item, NOON + timedelta(days=2), NOON + timedelta(days=9))
        assert services.get_restock_suggestions(today=TODAY) == []

    def test_one_off_items_never_suggested(self, app):
        item = make_item("Birthday candles", is_staple=False)
        buy(item, 60, 40, 20)
        assert suggestion_names() == []

    def test_item_on_trip_unchecked_not_suggested(self, app):
        milk = staple_bought("Milk", 16, 9)
        put_on_trip(milk)
        assert suggestion_names() == []

    def test_item_on_trip_checked_off_not_suggested(self, app):
        # Bought on the trip 30 days ago (clock set back), still on the active trip.
        milk = staple_bought("Milk", 60, 45)
        trip_item = put_on_trip(milk)
        services.check_off(trip_item.id, now=NOON - timedelta(days=30))
        # History now 60, 45, 30 -> usual 15, 30 since -> would be due if not on trip.
        assert suggestion_names() == []

    def test_item_on_finished_trip_is_suggested_again(self, app):
        milk = staple_bought("Milk", 30, 23)
        trip_item = put_on_trip(milk)
        services.check_off(trip_item.id, now=NOON - timedelta(days=16))
        services.finish_trip(trip_item.trip_id, now=NOON - timedelta(days=16))
        # History 30, 23, 16 -> usual 7, 16 since -> due, and no longer on an active trip.
        assert suggestion_names() == ["Milk"]
        [row] = services.get_restock_suggestions(today=TODAY)
        assert row["days_since_last"] == 16

    def test_undone_check_off_does_not_count(self, app):
        milk = staple_bought("Milk", 16, 9)  # usual 7, due today
        trip_item = put_on_trip(milk)
        services.check_off(trip_item.id, now=NOON - timedelta(days=1))
        assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 3
        services.undo_check_off(trip_item.id)
        assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 2
        services.remove_from_trip(trip_item.id)
        [row] = services.get_restock_suggestions(today=TODAY)
        assert row["item"].id == milk.id
        assert row["days_since_last"] == 9
        assert row["usual_days"] == 7

    def test_real_check_off_counts(self, app):
        milk = staple_bought("Milk", 16, 9)
        trip_item = put_on_trip(milk)
        services.check_off(trip_item.id, now=NOON - timedelta(days=2))
        services.finish_trip(trip_item.trip_id, now=NOON - timedelta(days=2))
        # 16, 9, 2 -> usual 7, 2 since -> not due.
        assert suggestion_names() == []

    def test_order_most_overdue_relative_to_interval(self, app):
        staple_bought("Monthly", 62, 32)     # usual 30, 32 since -> 1.07
        staple_bought("Weekly", 21, 14)      # usual 7, 14 since -> 2.0
        staple_bought("Fortnight", 42, 21)   # usual 21, 21 since -> 1.0
        staple_bought("Triple", 12, 9)       # usual 3, 9 since -> 3.0
        assert suggestion_names() == ["Triple", "Weekly", "Monthly", "Fortnight"]

    def test_ties_sorted_by_name_ignoring_case(self, app):
        staple_bought("banana", 21, 14)   # 2.0
        staple_bought("Apple", 30, 20)    # 2.0
        staple_bought("cherry", 14, 10)   # usual 4, 10 since -> 2.5
        staple_bought("Date", 28, 14)     # usual 14, 14 since -> 1.0
        staple_bought("apricot", 28, 14)  # 1.0
        assert suggestion_names() == ["cherry", "Apple", "banana", "apricot", "Date"]

    def test_display_values_are_whole_numbers(self, app):
        staple_bought("Thirds", 20, 17, 14, 10)  # gaps 3,3,4 -> 3.33 -> 3; 10 since
        staple_bought("TwoThirds", 21, 18, 14, 10)  # gaps 3,4,4 -> 3.67 -> 4; 10 since
        rows = {r["item"].display_name: r for r in services.get_restock_suggestions(today=TODAY)}
        assert rows["Thirds"]["usual_days"] == 3
        assert rows["TwoThirds"]["usual_days"] == 4
        for row in rows.values():
            assert isinstance(row["usual_days"], int)
            assert isinstance(row["days_since_last"], int)

    def test_one_day_interval(self, app):
        staple_bought("Bread", 3, 2, 1)
        [row] = services.get_restock_suggestions(today=TODAY)
        assert row["usual_days"] == 1
        assert row["days_since_last"] == 1

    def test_default_today_is_utc_today(self, app):
        item = make_item("Milk")
        now = utc_now()
        buy(item, now - timedelta(days=20), now - timedelta(days=10))
        assert [r["item"].id for r in services.get_restock_suggestions()] == [item.id]

    def test_many_items(self, app):
        for number in range(60):
            # usual 10; days since 10..69 -> all due, ratios increase with number.
            staple_bought(f"Item {number:02d}", 10 + number + 10, 10 + number)
        staple_bought("Not due", 20, 5)  # usual 15, 5 since
        names = suggestion_names()
        assert len(names) == 60
        assert "Not due" not in names
        assert names == [f"Item {n:02d}" for n in reversed(range(60))]

    def test_does_not_change_database(self, app):
        staple_bought("Milk", 16, 9)
        before = (PurchaseHistory.query.count(), TripItem.query.count())
        services.get_restock_suggestions(today=TODAY)
        assert (PurchaseHistory.query.count(), TripItem.query.count()) == before
        assert services.get_active_trip() is None


# ---------------------------------------------------------------------------
# seed.seed_sample_history
# ---------------------------------------------------------------------------


class TestSeedSampleHistory:
    def test_adds_purchases_on_empty_history(self, app):
        seed.seed()
        added = seed.seed_sample_history(today=NOON)
        assert added == 9
        assert PurchaseHistory.query.count() == 9
        for name, every, ago in [("Milk", 7, 9), ("Coffee", 14, 20), ("Eggs", 10, 4)]:
            item = services.find_item_by_name(name)
            days = services.purchase_days_by_item([item.id])[item.id]
            assert days == sorted(TODAY - timedelta(days=ago + k * every) for k in range(3))
        assert suggestion_names() == ["Coffee", "Milk"]  # 20/14 > 9/7; Eggs not due

    def test_second_run_adds_nothing(self, app):
        seed.seed()
        seed.seed_sample_history(today=NOON)
        assert seed.seed_sample_history(today=NOON) == 0
        assert PurchaseHistory.query.count() == 9

    def test_skips_when_any_real_history_exists(self, app):
        seed.seed()
        buy(services.find_item_by_name("Bread"), 3)
        assert seed.seed_sample_history(today=NOON) == 0
        assert PurchaseHistory.query.count() == 1

    def test_plain_seed_adds_no_purchases(self, app):
        seed.seed()
        seed.seed()
        assert PurchaseHistory.query.count() == 0

    def test_missing_items_skipped(self, app):
        make_item("Milk")
        assert seed.seed_sample_history(today=NOON) == 3
        assert {p.item.display_name for p in PurchaseHistory.query} == {"Milk"}

    def test_no_items_at_all(self, app):
        assert seed.seed_sample_history(today=NOON) == 0
        assert PurchaseHistory.query.count() == 0

    def test_non_staple_skipped(self, app):
        seed.seed()
        services.find_item_by_name("Milk").is_staple = False
        db.session.commit()
        assert seed.seed_sample_history(today=NOON) == 6
        names = {p.item.display_name for p in PurchaseHistory.query}
        assert names == {"Coffee", "Eggs"}


# ---------------------------------------------------------------------------
# Pantry page integration
# ---------------------------------------------------------------------------


def days_ago(n):
    return utc_now() - timedelta(days=n)


class TestPantryNudgeSection:
    def test_hidden_without_suggestions(self, client):
        make_item("Milk")
        text = page_text(client.get("/pantry"))
        assert "Probably running low?" not in text

    def test_hidden_with_only_one_off_or_single_purchase(self, client):
        candles = make_item("Candles", is_staple=False)
        buy(candles, days_ago(40), days_ago(20))
        milk = make_item("Milk")
        buy(milk, days_ago(30))
        assert "Probably running low?" not in page_text(client.get("/pantry"))

    def test_shown_for_due_staple(self, client):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))
        response = client.get("/pantry")
        assert response.status_code == 200
        text = page_text(response)
        assert "Probably running low?" in text
        assert "Based on how often you usually buy these" in text
        assert "Usually every 7 days · last bought 9 days ago" in text
        assert f'aria-label="Add Milk to trip"' in text
        assert f'action="/items/{milk.id}/running-low"' in text

    def test_singular_day(self, client):
        bread = make_item("Bread")
        buy(bread, days_ago(3), days_ago(2), days_ago(1))
        text = page_text(client.get("/pantry"))
        assert "Usually every 1 day · last bought 1 day ago" in text

    def test_not_due_staple_not_shown(self, client):
        eggs = make_item("Eggs")
        buy(eggs, days_ago(14), days_ago(4))
        text = page_text(client.get("/pantry"))
        assert "Probably running low?" not in text
        assert "Add Eggs to trip" not in text

    def test_one_tap_adds_to_trip_and_suggestion_disappears(self, client, htmx_headers):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))
        response = client.post(f"/items/{milk.id}/running-low", headers=htmx_headers)
        assert response.status_code == 200
        text = page_text(response)
        assert "Add Milk to trip" not in text
        assert "Probably running low?" not in text
        assert "On trip" in text
        trip = services.get_active_trip()
        assert TripItem.query.filter_by(trip_id=trip.id, item_id=milk.id).count() == 1
        assert "Probably running low?" not in page_text(client.get("/pantry"))

    def test_one_tap_without_htmx_redirects(self, client):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))
        response = client.post(f"/items/{milk.id}/running-low")
        assert response.status_code == 302
        assert TripItem.query.filter_by(item_id=milk.id).count() == 1

    def test_double_tap_does_not_duplicate(self, client, htmx_headers):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))
        client.post(f"/items/{milk.id}/running-low", headers=htmx_headers)
        client.post(f"/items/{milk.id}/running-low", headers=htmx_headers)
        assert TripItem.query.filter_by(item_id=milk.id).count() == 1
        from models import Trip
        assert Trip.query.count() == 1
        assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 2

    def test_only_tapped_item_removed_from_section(self, client, htmx_headers):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))
        coffee = make_item("Coffee")
        buy(coffee, days_ago(34), days_ago(20))
        text = page_text(client.post(f"/items/{milk.id}/running-low", headers=htmx_headers))
        assert "Probably running low?" in text
        assert "Add Coffee to trip" in text
        assert "Add Milk to trip" not in text

    def test_section_order_on_page(self, client):
        milk = make_item("Milk")
        buy(milk, days_ago(16), days_ago(9))      # 1.29
        coffee = make_item("Coffee")
        buy(coffee, days_ago(34), days_ago(20))   # 1.43
        text = page_text(client.get("/pantry"))
        assert text.index("Add Coffee to trip") < text.index("Add Milk to trip")


# ---------------------------------------------------------------------------
# Login / security
# ---------------------------------------------------------------------------

PASSWORD = "correct horse battery"


def make_password_app(tmp_path, csrf=False, **extra):
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-secret-key",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'login.db'}",
        "WTF_CSRF_ENABLED": csrf,
        "APP_PASSWORD": PASSWORD,
    }
    config.update(extra)
    return create_app(config)


@pytest.fixture
def no_delay(monkeypatch):
    monkeypatch.setattr(app_module, "WRONG_PASSWORD_DELAY_SECONDS", 0)


@pytest.fixture
def pw_app(tmp_path, no_delay):
    flask_app = make_password_app(tmp_path)
    with flask_app.app_context():
        yield flask_app
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def pw_client(pw_app):
    return pw_app.test_client()


def log_in(client, password=PASSWORD, next_page=None):
    data = {"password": password}
    if next_page is not None:
        data["next"] = next_page
    return client.post("/login", data=data)


class TestLoginRequired:
    def test_no_password_means_no_login(self, client):
        assert client.get("/pantry").status_code == 200
        assert "Log out" not in page_text(client.get("/pantry"))

    def test_get_redirects_with_next(self, pw_client):
        response = pw_client.get("/pantry")
        assert response.status_code == 302
        location = urlsplit(response.headers["Location"])
        assert location.path == "/login"
        assert parse_qs(location.query) == {"next": ["/pantry"]}

    def test_get_with_query_keeps_it_in_next(self, pw_client):
        response = pw_client.get("/stores?locate=1")
        assert response.status_code == 302
        location = urlsplit(response.headers["Location"])
        assert location.path == "/login"
        assert parse_qs(location.query) == {"next": ["/stores?locate=1"]}

    def test_htmx_gets_401_with_hx_redirect(self, pw_client, htmx_headers):
        response = pw_client.get("/pantry", headers=htmx_headers)
        assert response.status_code == 401
        assert response.headers["HX-Redirect"] == "/login"

    def test_post_changes_nothing(self, pw_client, htmx_headers):
        milk = make_item("Milk")
        response = pw_client.post(f"/items/{milk.id}/running-low")
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
        response = pw_client.post(f"/items/{milk.id}/running-low", headers=htmx_headers)
        assert response.status_code == 401
        assert response.headers["HX-Redirect"] == "/login"
        response = pw_client.post("/items", data={"name": "Butter", "staple": "1"})
        assert response.status_code == 302
        assert TripItem.query.count() == 0
        assert services.get_active_trip() is None
        assert Item.query.count() == 1

    def test_login_page_and_static_open(self, pw_client):
        assert pw_client.get("/login").status_code == 200
        response = pw_client.get("/static/css/app.css")
        assert response.status_code == 200
        response.close()

    def test_every_page_protected(self, pw_client):
        for path in ["/", "/pantry", "/trip", "/stores", "/items/suggest?q=mi"]:
            assert pw_client.get(path).status_code == 302, path


class TestLoginForm:
    def test_wrong_password(self, pw_client):
        response = log_in(pw_client, "wrong password!")
        assert response.status_code == 401
        assert "That password isn't right." in page_text(response)
        assert pw_client.get("/pantry").status_code == 302

    def test_empty_password(self, pw_client):
        response = pw_client.post("/login", data={})
        assert response.status_code == 401
        assert pw_client.get("/pantry").status_code == 302

    def test_wrong_password_waits(self, tmp_path, monkeypatch):
        waits = []
        monkeypatch.setattr(app_module.time, "sleep", waits.append)
        flask_app = make_password_app(tmp_path)
        with flask_app.app_context():
            log_in(flask_app.test_client(), "nope")
            db.engine.dispose()
        assert waits == [app_module.WRONG_PASSWORD_DELAY_SECONDS]
        assert app_module.WRONG_PASSWORD_DELAY_SECONDS >= 0.5

    def test_right_password_logs_in(self, pw_client):
        response = log_in(pw_client)
        assert response.status_code == 302
        assert response.headers["Location"] == "/pantry"
        page = pw_client.get("/pantry")
        assert page.status_code == 200
        assert "Log out" in page_text(page)

    def test_session_is_permanent_and_httponly(self, pw_client):
        response = log_in(pw_client)
        cookie = response.headers["Set-Cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie
        match = re.search(r"Expires=([^;]+)", cookie)
        assert match, cookie
        expires = datetime.strptime(match.group(1), "%a, %d %b %Y %H:%M:%S GMT")
        assert timedelta(days=89) < expires - utc_now() <= timedelta(days=91)

    def test_password_is_case_sensitive(self, pw_client):
        assert log_in(pw_client, PASSWORD.upper()).status_code == 401

    def test_already_logged_in_login_page_redirects(self, pw_client):
        log_in(pw_client)
        response = pw_client.get("/login?next=/trip")
        assert response.status_code == 302
        assert response.headers["Location"] == "/trip"

    def test_login_form_carries_next(self, pw_client):
        text = page_text(pw_client.get("/login?next=/trip"))
        assert 'name="next" value="/trip"' in text

    @pytest.mark.parametrize("next_page", ["/trip", "/stores?locate=1", "/pantry#x"])
    def test_next_on_this_site(self, pw_client, next_page):
        response = log_in(pw_client, next_page=next_page)
        assert response.status_code == 302
        assert response.headers["Location"] == next_page

    @pytest.mark.parametrize("next_page", [
        "//evil.example",
        "//evil.example/pantry",
        "/\\evil.example",
        "https://evil.example/",
        "http://evil.example",
        "javascript:alert(1)",
        "evil.example",
        "",
        "\\\\evil.example",
    ])
    def test_next_offsite_goes_to_pantry(self, pw_client, next_page):
        response = log_in(pw_client, next_page=next_page)
        assert response.status_code == 302
        assert response.headers["Location"] == "/pantry"

    def test_next_with_tab_is_not_an_open_redirect(self, pw_client):
        # Browsers remove tab characters from URLs (WHATWG URL parsing), so a
        # Location of "/<TAB>/evil.example" is followed as "//evil.example",
        # i.e. another site. Spec: next must never send the user elsewhere.
        response = log_in(pw_client, next_page="/\t/evil.example")
        assert response.status_code == 302
        location = re.sub(r"[\t\r\n]", "", response.headers["Location"])
        assert not location.startswith(("//", "/\\")), repr(response.headers["Location"])

    @pytest.mark.parametrize("next_page", ["/\n/evil.example", "/\r/evil.example"])
    def test_next_with_newline_goes_to_pantry_not_crash(self, pw_app, next_page):
        # Not a path on this site -> spec says go to Pantry. Run as the real
        # server would (exceptions turned into responses, not raised).
        pw_app.config["TESTING"] = False
        pw_app.config["PROPAGATE_EXCEPTIONS"] = False
        response = log_in(pw_app.test_client(), next_page=next_page)
        assert response.status_code == 302, response.status_code
        assert response.headers["Location"] == "/pantry"

    def test_next_offsite_via_get_query(self, pw_client):
        pw_client.get("/login?next=//evil.example")
        log_in(pw_client)
        response = pw_client.get("/login?next=https://evil.example")
        assert response.headers["Location"] == "/pantry"


class TestLogout:
    def test_logout_requires_login_again(self, pw_client):
        log_in(pw_client)
        response = pw_client.post("/logout")
        assert response.status_code == 302
        assert response.headers["Location"] == "/login"
        assert pw_client.get("/pantry").status_code == 302

    def test_logout_is_post_only(self, pw_client):
        log_in(pw_client)
        assert pw_client.get("/logout").status_code == 405
        assert pw_client.get("/pantry").status_code == 200

    def test_password_change_logs_out(self, pw_app, pw_client):
        log_in(pw_client)
        assert pw_client.get("/pantry").status_code == 200
        pw_app.config["APP_PASSWORD"] = "a brand new password"
        assert pw_client.get("/pantry").status_code == 302
        assert log_in(pw_client, PASSWORD).status_code == 401
        assert log_in(pw_client, "a brand new password").status_code == 302
        assert pw_client.get("/pantry").status_code == 200

    def test_forged_cookie_without_fingerprint(self, pw_client):
        with pw_client.session_transaction() as sess:
            sess["login"] = "not-the-fingerprint"
        assert pw_client.get("/pantry").status_code == 302


class TestSecurityHeaders:
    EXPECTED = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
        "Permissions-Policy": "geolocation=(self), camera=(), microphone=()",
    }

    def check(self, response):
        for name, value in self.EXPECTED.items():
            assert response.headers.get(name) == value, name

    def test_headers_without_password(self, client):
        response = client.get("/pantry")
        self.check(response)
        assert "no-store" not in response.headers.get("Cache-Control", "")
        assert "Strict-Transport-Security" not in response.headers

    def test_headers_on_errors_and_redirects(self, client, pw_client):
        self.check(client.get("/no-such-page"))
        self.check(pw_client.get("/pantry"))
        self.check(log_in(pw_client, "wrong"))

    def test_no_store_with_password(self, pw_client):
        assert pw_client.get("/login").headers.get("Cache-Control") == "no-store"
        log_in(pw_client)
        response = pw_client.get("/pantry")
        self.check(response)
        assert response.headers.get("Cache-Control") == "no-store"

    def test_static_not_no_store(self, pw_client):
        response = pw_client.get("/static/css/app.css")
        self.check(response)
        assert "no-store" not in response.headers.get("Cache-Control", "")
        response.close()


class TestProduction:
    LONG_KEY = "k" * 40

    @pytest.fixture
    def production(self, monkeypatch, tmp_path):
        monkeypatch.setenv("APP_ENV", "production")
        monkeypatch.setenv("SECRET_KEY", self.LONG_KEY)
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'prod.db'}")
        monkeypatch.delenv("APP_PASSWORD", raising=False)
        return tmp_path

    def config(self, tmp_path, **extra):
        values = {"TESTING": True, "SECRET_KEY": self.LONG_KEY,
                  "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'p.db'}"}
        values.update(extra)
        return values

    def test_short_password_refused(self, production):
        with pytest.raises(RuntimeError):
            create_app(self.config(production, APP_PASSWORD="short"))

    def test_eleven_char_password_refused(self, production):
        with pytest.raises(RuntimeError):
            create_app(self.config(production, APP_PASSWORD="x" * 11))

    def test_empty_password_refused(self, production):
        with pytest.raises(RuntimeError):
            create_app(self.config(production, APP_PASSWORD=""))

    def test_missing_password_from_env_refused(self, production):
        with pytest.raises(RuntimeError):
            create_app()

    def test_short_env_password_refused(self, production, monkeypatch):
        monkeypatch.setenv("APP_PASSWORD", "tooshort")
        with pytest.raises(RuntimeError):
            create_app()

    @pytest.mark.parametrize("key", ["", "change-me", "k" * 31])
    def test_weak_secret_key_refused(self, production, monkeypatch, key):
        monkeypatch.setenv("SECRET_KEY", key)
        monkeypatch.setenv("APP_PASSWORD", "x" * 12)
        with pytest.raises(RuntimeError):
            create_app()

    def test_test_config_without_password_skips_check(self, production):
        flask_app = create_app(self.config(production))
        with flask_app.app_context():
            db.engine.dispose()

    def test_good_settings_start_and_are_secure(self, production, monkeypatch):
        monkeypatch.setenv("APP_PASSWORD", "x" * 12)
        flask_app = create_app()
        try:
            assert flask_app.debug is False
            assert flask_app.config["SESSION_COOKIE_SECURE"] is True
            assert flask_app.config["SESSION_COOKIE_HTTPONLY"] is True
            assert flask_app.config["SESSION_COOKIE_SAMESITE"] == "Lax"
            assert flask_app.config["SQLALCHEMY_DATABASE_URI"].endswith("prod.db")
            client = flask_app.test_client()
            response = client.get("/login", base_url="https://localhost")
            assert response.status_code == 200
            assert "Strict-Transport-Security" in response.headers
            assert response.headers["Cache-Control"] == "no-store"
            response = client.post("/login", data={"password": "x" * 12},
                                   base_url="https://localhost")
            # CSRF is on in production: a post without a token changes nothing.
            assert response.status_code == 400
            assert client.get("/pantry", base_url="https://localhost").status_code == 302
        finally:
            with flask_app.app_context():
                db.engine.dispose()

    def test_production_errors_have_no_traceback(self, production, monkeypatch):
        monkeypatch.setenv("APP_PASSWORD", "x" * 12)
        flask_app = create_app()
        try:
            response = flask_app.test_client().get("/no-such-page", base_url="https://localhost")
            assert response.status_code in (302, 404)
            assert "Traceback" not in response.get_data(as_text=True)
        finally:
            with flask_app.app_context():
                db.engine.dispose()


class TestLoginWithCsrf:
    """CSRF on. No app context is held open during requests: an outer context
    would share flask.g (and flask-wtf's cached token) between requests,
    which a real server never does."""

    @pytest.fixture
    def csrf_pw_app(self, tmp_path, no_delay):
        flask_app = make_password_app(tmp_path, csrf=True)
        yield flask_app
        with flask_app.app_context():
            db.session.remove()
            db.engine.dispose()

    @pytest.fixture
    def csrf_client(self, csrf_pw_app):
        return csrf_pw_app.test_client()

    def log_in(self, client, **extra):
        token = get_csrf_token(client, "/login")
        return client.post("/login", data={"password": PASSWORD, "csrf_token": token, **extra})

    def test_login_with_token(self, csrf_client):
        response = self.log_in(csrf_client, next="/trip")
        assert response.status_code == 302
        assert response.headers["Location"] == "/trip"
        assert csrf_client.get("/trip").status_code == 200

    def test_login_without_token_rejected(self, csrf_client):
        response = csrf_client.post("/login", data={"password": PASSWORD})
        assert response.status_code == 400
        assert csrf_client.get("/pantry").status_code == 302

    def test_logout_needs_token(self, csrf_client):
        self.log_in(csrf_client)
        assert csrf_client.post("/logout").status_code == 400
        assert csrf_client.get("/pantry").status_code == 200
        token = get_csrf_token(csrf_client, "/pantry")
        assert csrf_client.post("/logout", data={"csrf_token": token}).status_code == 302
        assert csrf_client.get("/pantry").status_code == 302

    def test_nudge_tap_with_csrf_when_logged_in(self, csrf_pw_app, csrf_client):
        self.log_in(csrf_client)
        with csrf_pw_app.app_context():
            milk = make_item("Milk")
            buy(milk, days_ago(16), days_ago(9))
            milk_id = milk.id
        page = csrf_client.get("/pantry").get_data(as_text=True)
        assert 'aria-label="Add Milk to trip"' in page
        token = get_csrf_token(csrf_client, "/pantry")
        response = csrf_client.post(f"/items/{milk_id}/running-low",
                                    data={"csrf_token": token}, headers={"HX-Request": "true"})
        assert response.status_code == 200
        assert "Add Milk to trip" not in response.get_data(as_text=True)
        with csrf_pw_app.app_context():
            assert TripItem.query.filter_by(item_id=milk_id).count() == 1
