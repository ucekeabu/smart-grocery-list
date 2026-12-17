"""Unit tests for services.py (the business rules) and seed.py.

Each test uses the `app` fixture from conftest.py, which gives it a fresh,
empty temporary SQLite database. Nothing here touches instance/grocery.db.
"""

from datetime import datetime, timedelta

import pytest

import seed
import services
from models import (
    TRIP_ACTIVE,
    TRIP_COMPLETED,
    AisleMapping,
    Item,
    PurchaseHistory,
    Store,
    Trip,
    TripItem,
    db,
)
from services import GroceryError

# A fixed point in time, so timestamps in tests never depend on the clock.
T0 = datetime(2026, 1, 1, 10, 0, 0)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def db_session(app):
    """The database session, inside the app context the `app` fixture opened."""
    return db.session


def add_staple(name):
    """Add a staple to the pantry (not to the trip) and return it."""
    item, _ = services.add_item(name, as_staple=True, add_to_trip=False)
    return item


def add_to_trip(name, as_staple=False):
    """Put an item on the active trip and return its TripItem row."""
    item, _ = services.add_item(name, as_staple=as_staple, add_to_trip=True)
    trip = services.get_active_trip()
    return services.find_trip_item(trip, item)


def count(model):
    return db.session.query(model).count()


# ---------------------------------------------------------------------------
# clean_display_name
# ---------------------------------------------------------------------------


class TestCleanDisplayName:
    def test_trims_and_collapses_spaces(self, app):
        """Leading/trailing spaces go, inner runs of spaces become one."""
        assert services.clean_display_name("  Oat   Milk ") == "Oat Milk"

    def test_keeps_capitalisation(self, app):
        """The user's capitalisation is kept as typed."""
        assert services.clean_display_name("iPhone Charger") == "iPhone Charger"

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n", None])
    def test_rejects_empty_or_whitespace(self, app, raw):
        """Empty or whitespace-only names are refused with a friendly error."""
        with pytest.raises(GroceryError):
            services.clean_display_name(raw)

    def test_allows_exactly_100_characters(self, app):
        """100 characters is the maximum allowed length."""
        name = "a" * 100
        assert services.clean_display_name(name) == name

    def test_rejects_101_characters(self, app):
        """101 characters is too long."""
        with pytest.raises(GroceryError):
            services.clean_display_name("a" * 101)

    def test_length_checked_after_trimming(self, app):
        """Surrounding spaces don't count towards the 100-character limit."""
        name = "   " + "b" * 100 + "   "
        assert services.clean_display_name(name) == "b" * 100

    def test_unicode_and_emoji_are_kept(self, app):
        """International names and emoji (including joined emoji) survive."""
        assert services.clean_display_name(" Crème fraîche ") == "Crème fraîche"
        assert services.clean_display_name("🍌 Bananas") == "🍌 Bananas"
        assert services.clean_display_name("👨‍🍳 kit") == "👨‍🍳 kit"

    def test_control_characters_become_spaces(self, app):
        """Tabs/newlines/NUL inside a name are treated as spaces."""
        assert services.clean_display_name("Oat\tMilk\x00") == "Oat Milk"


# ---------------------------------------------------------------------------
# normalize_name / find_item_by_name
# ---------------------------------------------------------------------------


class TestNormalizeName:
    @pytest.mark.parametrize("raw", ["Milk", "milk", " Milk ", "MILK", "  mIlK\t"])
    def test_case_and_space_variants_match(self, app, raw):
        """All spellings of milk share the same matching key."""
        assert services.normalize_name(raw) == "milk"

    def test_accent_forms_match(self, app):
        """'é' typed as one character or as e + accent gives the same key."""
        composed = "Café"
        decomposed = "Café"
        assert services.normalize_name(composed) == services.normalize_name(decomposed)

    def test_german_sharp_s(self, app):
        """casefold() treats 'ß' and 'SS' alike."""
        assert services.normalize_name("Straße") == services.normalize_name("STRASSE")

    def test_rejects_empty(self, app):
        with pytest.raises(GroceryError):
            services.normalize_name("   ")


class TestFindItemByName:
    def test_finds_item_ignoring_case_and_spaces(self, app):
        """find_item_by_name matches regardless of case/whitespace."""
        milk = add_staple("Milk")
        assert services.find_item_by_name("  mILK ") == milk

    def test_returns_none_when_missing(self, app):
        assert services.find_item_by_name("Caviar") is None


# ---------------------------------------------------------------------------
# Trips: get_active_trip / get_or_create_active_trip / find_trip_item
# ---------------------------------------------------------------------------


class TestActiveTrip:
    def test_no_active_trip_on_empty_database(self, app):
        assert services.get_active_trip() is None

    def test_get_or_create_creates_one_trip(self, app, db_session):
        """The first call creates an active trip."""
        trip = services.get_or_create_active_trip()
        db_session.commit()
        assert trip.status == TRIP_ACTIVE
        assert count(Trip) == 1

    def test_get_or_create_reuses_existing_trip(self, app, db_session):
        """A second call returns the same trip instead of starting another."""
        first = services.get_or_create_active_trip()
        db_session.commit()
        second = services.get_or_create_active_trip()
        db_session.commit()
        assert first.id == second.id
        assert count(Trip) == 1

    def test_find_trip_item_with_no_trip(self, app):
        """find_trip_item returns None when there is no trip at all."""
        milk = add_staple("Milk")
        assert services.find_trip_item(None, milk) is None

    def test_find_trip_item_when_item_not_on_trip(self, app):
        add_to_trip("Bread")
        milk = add_staple("Milk")
        assert services.find_trip_item(services.get_active_trip(), milk) is None

    def test_find_trip_item_when_on_trip(self, app):
        trip_item = add_to_trip("Bread")
        bread = services.find_item_by_name("bread")
        assert services.find_trip_item(services.get_active_trip(), bread) == trip_item


# ---------------------------------------------------------------------------
# should_add_to_trip
# ---------------------------------------------------------------------------


class TestShouldAddToTrip:
    def test_pantry_staple_is_not_added_to_trip(self):
        """From Pantry, a staple is only saved to the Pantry."""
        assert services.should_add_to_trip("pantry", as_staple=True) is False

    def test_pantry_one_off_goes_on_trip(self):
        """From Pantry, a one-off item goes on the Trip."""
        assert services.should_add_to_trip("pantry", as_staple=False) is True

    def test_trip_staple_goes_on_trip(self):
        """From Trip, a staple is saved AND put on the Trip."""
        assert services.should_add_to_trip("trip", as_staple=True) is True

    def test_trip_one_off_goes_on_trip(self):
        """From Trip, a one-off goes on the Trip."""
        assert services.should_add_to_trip("trip", as_staple=False) is True


# ---------------------------------------------------------------------------
# add_item
# ---------------------------------------------------------------------------


class TestAddItem:
    def test_new_staple_saved_to_pantry_only(self, app):
        """Adding a staple without add_to_trip creates no trip."""
        item, message = services.add_item("Milk", as_staple=True, add_to_trip=False)
        assert item.is_staple is True
        assert item.display_name == "Milk"
        assert item.normalized_name == "milk"
        assert item.category == "Dairy"  # Corrected in Stage 4: new items now get a guessed category (spec: "Assign every item a default category"); before Stage 4 this was "Other".
        assert services.get_active_trip() is None
        assert count(TripItem) == 0
        assert "Milk" in message

    def test_new_staple_added_to_trip_too(self, app):
        """A staple added from the Trip page is both a staple and on the trip."""
        item, _ = services.add_item("Milk", as_staple=True, add_to_trip=True)
        assert item.is_staple is True
        trip = services.get_active_trip()
        assert trip is not None
        assert services.find_trip_item(trip, item) is not None

    def test_new_one_off_goes_on_trip_not_pantry(self, app):
        """A one-off item is on the trip but not shown in the Pantry."""
        item, _ = services.add_item("Birthday Candles", as_staple=False, add_to_trip=True)
        assert item.is_staple is False
        assert services.find_trip_item(services.get_active_trip(), item) is not None
        assert services.get_pantry_rows() == []

    @pytest.mark.parametrize("variant", ["milk", " Milk ", "MILK", "  mIlK  "])
    def test_no_duplicate_item_for_name_variants(self, app, variant):
        """'Milk', 'milk' and ' Milk ' are the same item."""
        first = add_staple("Milk")
        second, message = services.add_item(variant, as_staple=True, add_to_trip=False)
        assert second.id == first.id
        assert count(Item) == 1
        assert "already in your pantry" in message

    def test_original_display_name_is_kept(self, app):
        """Re-adding with different capitalisation keeps the first display name."""
        add_staple("Oat Milk")
        item, _ = services.add_item("  OAT   MILK ", as_staple=True, add_to_trip=False)
        assert item.display_name == "Oat Milk"

    def test_adding_twice_to_trip_creates_one_trip_item(self, app):
        """Adding the same item to the trip twice gives one TripItem."""
        services.add_item("Eggs", as_staple=False, add_to_trip=True)
        _, message = services.add_item("eggs", as_staple=False, add_to_trip=True)
        assert count(Item) == 1
        assert count(TripItem) == 1
        assert "already on your trip" in message

    def test_one_off_promoted_to_staple(self, app):
        """Adding an existing one-off as a staple promotes it."""
        one_off, _ = services.add_item("Lemons", as_staple=False, add_to_trip=True)
        item, message = services.add_item("lemons", as_staple=True, add_to_trip=False)
        assert item.id == one_off.id
        assert item.is_staple is True
        assert "now a staple" in message
        assert count(Item) == 1

    def test_staple_never_demoted_by_one_off(self, app):
        """Adding an existing staple as 'just this once' keeps it a staple."""
        add_staple("Milk")
        item, _ = services.add_item("milk", as_staple=False, add_to_trip=True)
        assert item.is_staple is True
        assert services.find_trip_item(services.get_active_trip(), item) is not None

    def test_adding_item_already_bought_on_trip(self, app):
        """Adding an item already checked off this trip doesn't re-add it."""
        trip_item = add_to_trip("Bread")
        services.check_off(trip_item.id, now=T0)
        _, message = services.add_item("bread", as_staple=False, add_to_trip=True)
        assert "already bought" in message
        assert count(TripItem) == 1
        assert count(PurchaseHistory) == 1

    @pytest.mark.parametrize("bad", ["", "    ", "a" * 101])
    def test_invalid_names_rejected_without_db_change(self, app, bad):
        """Bad names raise GroceryError and create nothing."""
        with pytest.raises(GroceryError):
            services.add_item(bad, as_staple=True, add_to_trip=True)
        assert count(Item) == 0
        assert count(Trip) == 0

    def test_unicode_and_emoji_items(self, app):
        """Unicode and emoji names are stored and matched correctly."""
        item = add_staple("Crème Fraîche 🧀")
        assert item.display_name == "Crème Fraîche 🧀"
        again, _ = services.add_item("crème fraîche 🧀", as_staple=True, add_to_trip=False)
        assert again.id == item.id

    def test_all_trip_adds_share_one_active_trip(self, app):
        """Several adds use the same active trip."""
        add_to_trip("A")
        add_to_trip("B")
        add_to_trip("C", as_staple=True)
        assert count(Trip) == 1
        assert count(TripItem) == 3


# ---------------------------------------------------------------------------
# mark_running_low
# ---------------------------------------------------------------------------


class TestMarkRunningLow:
    def test_adds_staple_to_new_trip(self, app):
        """Running low with no active trip starts one with the item on it."""
        milk = add_staple("Milk")
        message = services.mark_running_low(milk.id)
        trip = services.get_active_trip()
        assert trip is not None
        assert services.find_trip_item(trip, milk) is not None
        assert message == "Added Milk to your trip."

    def test_already_on_trip_no_duplicate(self, app):
        """Pressing Running low twice keeps a single trip entry."""
        milk = add_staple("Milk")
        services.mark_running_low(milk.id)
        message = services.mark_running_low(milk.id)
        assert count(TripItem) == 1
        assert "already on your trip" in message

    def test_already_bought_no_duplicate(self, app):
        """Running low on an item bought this trip doesn't add it again."""
        milk = add_staple("Milk")
        services.mark_running_low(milk.id)
        trip_item = services.find_trip_item(services.get_active_trip(), milk)
        services.check_off(trip_item.id, now=T0)
        message = services.mark_running_low(milk.id)
        assert count(TripItem) == 1
        assert count(PurchaseHistory) == 1
        assert "already bought" in message

    def test_unknown_item_raises(self, app):
        with pytest.raises(GroceryError):
            services.mark_running_low(9999)
        assert count(Trip) == 0

    def test_running_low_after_trip_finished_starts_new_trip(self, app):
        """After a trip is finished, Running low puts the staple on a new trip."""
        milk = add_staple("Milk")
        services.mark_running_low(milk.id)
        old_trip = services.get_active_trip()
        trip_item = services.find_trip_item(old_trip, milk)
        services.check_off(trip_item.id, now=T0)
        services.finish_trip(old_trip.id, now=T0 + timedelta(hours=1))

        services.mark_running_low(milk.id)
        new_trip = services.get_active_trip()
        assert new_trip.id != old_trip.id
        assert services.find_trip_item(new_trip, milk) is not None


# ---------------------------------------------------------------------------
# update_staple
# ---------------------------------------------------------------------------


class TestUpdateStaple:
    def test_rename_and_change_category(self, app):
        milk = add_staple("Milk")
        item = services.update_staple(milk.id, "  Whole   Milk ", "Dairy")
        assert item.display_name == "Whole Milk"
        assert item.normalized_name == "whole milk"
        assert item.category == "Dairy"

    def test_change_only_capitalisation_of_own_name(self, app):
        """Renaming 'milk' to 'Milk' is allowed (it's the same item)."""
        milk = add_staple("milk")
        item = services.update_staple(milk.id, "Milk", "Dairy")
        assert item.display_name == "Milk"

    def test_rename_to_existing_name_refused(self, app):
        """Renaming to another item's name (any case) is refused."""
        add_staple("Milk")
        bread = add_staple("Bread")
        with pytest.raises(GroceryError):
            # Corrected in Stage 4: was "Bakery", which Bread now already is, so
            # the category check below could no longer catch a half-applied update.
            services.update_staple(bread.id, " MILK ", "Snacks")
        db.session.expire_all()
        assert db.session.get(Item, bread.id).display_name == "Bread"
        assert db.session.get(Item, bread.id).category == "Bakery"  # Corrected in Stage 4: new items now get a guessed category (spec: "Assign every item a default category"); before Stage 4 this was "Other".

    def test_invalid_category_refused(self, app):
        milk = add_staple("Milk")
        with pytest.raises(GroceryError):
            services.update_staple(milk.id, "Milk", "Not A Category")
        db.session.expire_all()
        assert db.session.get(Item, milk.id).category == "Dairy"  # Corrected in Stage 4: new items now get a guessed category (spec: "Assign every item a default category"); before Stage 4 this was "Other".

    def test_empty_name_refused(self, app):
        milk = add_staple("Milk")
        with pytest.raises(GroceryError):
            services.update_staple(milk.id, "   ", "Dairy")
        db.session.expire_all()
        assert db.session.get(Item, milk.id).display_name == "Milk"

    def test_unknown_item_refused(self, app):
        with pytest.raises(GroceryError):
            services.update_staple(9999, "Milk", "Dairy")


# ---------------------------------------------------------------------------
# remove_staple
# ---------------------------------------------------------------------------


class TestRemoveStaple:
    def test_removed_staple_leaves_pantry_but_row_kept(self, app):
        """Removing a staple keeps the Item row (as a non-staple)."""
        milk = add_staple("Milk")
        services.remove_staple(milk.id)
        assert services.get_pantry_rows() == []
        assert db.session.get(Item, milk.id).is_staple is False
        assert count(Item) == 1

    def test_purchase_history_survives_remove_staple(self, app):
        """Purchases of a removed staple are kept."""
        trip_item = add_to_trip("Milk", as_staple=True)
        services.check_off(trip_item.id, now=T0)
        services.remove_staple(trip_item.item_id)
        assert count(PurchaseHistory) == 1

    def test_removed_staple_stays_on_current_trip(self, app):
        """Per the docstring: an item on the trip stays there after removal."""
        trip_item = add_to_trip("Milk", as_staple=True)
        services.remove_staple(trip_item.item_id)
        _, to_buy, _ = services.get_trip_lists()
        assert [ti.id for ti in to_buy] == [trip_item.id]

    def test_unknown_item_refused(self, app):
        with pytest.raises(GroceryError):
            services.remove_staple(9999)

    def test_re_adding_removed_staple_reuses_row(self, app):
        """Adding a removed staple again re-promotes the same row."""
        milk = add_staple("Milk")
        services.remove_staple(milk.id)
        again = add_staple("milk")
        assert again.id == milk.id
        assert again.is_staple is True
        assert again.display_name == "Milk"


# ---------------------------------------------------------------------------
# check_off / undo_check_off
# ---------------------------------------------------------------------------


class TestCheckOff:
    def test_check_off_records_one_purchase(self, app):
        """Checking off marks the item and stores exactly one purchase."""
        trip_item = add_to_trip("Milk", as_staple=True)
        result = services.check_off(trip_item.id, now=T0)
        assert result.is_checked is True
        assert result.checked_at == T0
        purchases = PurchaseHistory.query.all()
        assert len(purchases) == 1
        assert purchases[0].item_id == trip_item.item_id
        assert purchases[0].trip_item_id == trip_item.id
        assert purchases[0].purchased_at == T0

    def test_check_off_twice_is_idempotent(self, app):
        """A double-tap never creates a second purchase record."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        services.check_off(trip_item.id, now=T0 + timedelta(minutes=5))
        assert count(PurchaseHistory) == 1
        # The first check-off time is kept.
        assert db.session.get(TripItem, trip_item.id).checked_at == T0

    def test_purchase_stores_trip_store(self, app):
        """The purchase remembers the trip's store at check-off time."""
        store = Store(name="Test Store", address="1 Test Rd")
        db.session.add(store)
        db.session.commit()
        trip_item = add_to_trip("Milk")
        trip_item.trip.store_id = store.id
        db.session.commit()

        services.check_off(trip_item.id, now=T0)
        assert PurchaseHistory.query.one().store_id == store.id

    def test_purchase_store_is_none_without_store(self, app):
        """Stage 1 trips have no store, so the purchase's store is empty."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        assert PurchaseHistory.query.one().store_id is None

    def test_purchase_store_not_rewritten_when_trip_store_changes(self, app):
        """Changing the trip's store later leaves the old purchase alone."""
        first = Store(name="A", address="1 A St")
        second = Store(name="B", address="2 B St")
        db.session.add_all([first, second])
        db.session.commit()
        trip_item = add_to_trip("Milk")
        trip_item.trip.store_id = first.id
        db.session.commit()
        services.check_off(trip_item.id, now=T0)
        trip_item.trip.store_id = second.id
        db.session.commit()
        assert PurchaseHistory.query.one().store_id == first.id

    def test_check_off_unknown_trip_item(self, app):
        with pytest.raises(GroceryError):
            services.check_off(9999, now=T0)

    def test_check_off_on_finished_trip_refused(self, app):
        """Items on a finished trip can't be checked off."""
        trip_item = add_to_trip("Milk")
        trip_id = trip_item.trip_id
        services.finish_trip(trip_id, carry_over_unchecked=False, now=T0)
        with pytest.raises(GroceryError):
            services.check_off(trip_item.id, now=T0)
        assert count(PurchaseHistory) == 0
        assert db.session.get(TripItem, trip_item.id).is_checked is False


class TestUndoCheckOff:
    def test_undo_removes_purchase_record(self, app):
        """Undo deletes the mistaken purchase and unchecks the item."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        result = services.undo_check_off(trip_item.id)
        assert result.is_checked is False
        assert result.checked_at is None
        assert count(PurchaseHistory) == 0

    def test_undo_keeps_other_purchases(self, app):
        """Undo only removes the purchase for that one check-off."""
        milk = add_to_trip("Milk")
        bread = add_to_trip("Bread")
        services.check_off(milk.id, now=T0)
        services.check_off(bread.id, now=T0)
        services.undo_check_off(milk.id)
        remaining = PurchaseHistory.query.all()
        assert [p.trip_item_id for p in remaining] == [bread.id]

    def test_undo_on_unchecked_item_does_nothing(self, app):
        trip_item = add_to_trip("Milk")
        result = services.undo_check_off(trip_item.id)
        assert result.is_checked is False
        assert count(PurchaseHistory) == 0

    def test_check_undo_check_gives_one_purchase(self, app):
        """Check, undo, check again leaves exactly one purchase."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        services.undo_check_off(trip_item.id)
        services.check_off(trip_item.id, now=T0 + timedelta(minutes=1))
        purchases = PurchaseHistory.query.all()
        assert len(purchases) == 1
        assert purchases[0].purchased_at == T0 + timedelta(minutes=1)

    def test_undo_unknown_trip_item(self, app):
        with pytest.raises(GroceryError):
            services.undo_check_off(9999)

    def test_undo_on_finished_trip_refused(self, app):
        """A finished trip's purchases can't be undone."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        services.finish_trip(trip_item.trip_id, now=T0 + timedelta(hours=1))
        with pytest.raises(GroceryError):
            services.undo_check_off(trip_item.id)
        assert count(PurchaseHistory) == 1
        assert db.session.get(TripItem, trip_item.id).is_checked is True


# ---------------------------------------------------------------------------
# remove_from_trip
# ---------------------------------------------------------------------------


class TestRemoveFromTrip:
    def test_remove_unchecked_item(self, app):
        """An unbought item can be taken off the trip; the Item row stays."""
        trip_item = add_to_trip("Milk", as_staple=True)
        name = services.remove_from_trip(trip_item.id)
        assert name == "Milk"
        assert count(TripItem) == 0
        assert count(Item) == 1

    def test_remove_checked_item_refused(self, app):
        """A checked-off item must be undone before removal."""
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        with pytest.raises(GroceryError):
            services.remove_from_trip(trip_item.id)
        assert count(TripItem) == 1
        assert count(PurchaseHistory) == 1

    def test_remove_unknown_trip_item(self, app):
        with pytest.raises(GroceryError):
            services.remove_from_trip(9999)

    def test_remove_from_finished_trip_refused(self, app):
        trip_item = add_to_trip("Milk")
        services.finish_trip(trip_item.trip_id, carry_over_unchecked=False, now=T0)
        with pytest.raises(GroceryError):
            services.remove_from_trip(trip_item.id)
        assert db.session.get(TripItem, trip_item.id) is not None

    def test_removed_staple_shows_as_available_in_pantry(self, app):
        """After removal from the trip, the staple is no longer 'on trip'."""
        trip_item = add_to_trip("Milk", as_staple=True)
        services.remove_from_trip(trip_item.id)
        rows = services.get_pantry_rows()
        assert rows[0]["trip_status"] is None


# ---------------------------------------------------------------------------
# finish_trip
# ---------------------------------------------------------------------------


class TestFinishTrip:
    def test_finish_marks_completed(self, app):
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        finish_time = T0 + timedelta(hours=1)
        message = services.finish_trip(trip_item.trip_id, now=finish_time)
        trip = db.session.get(Trip, trip_item.trip_id)
        assert trip.status == TRIP_COMPLETED
        assert trip.completed_at == finish_time
        assert services.get_active_trip() is None
        assert "1 item." in message

    def test_finish_preserves_purchase_history(self, app):
        """Purchases are still there after the trip is finished."""
        a = add_to_trip("Milk", as_staple=True)
        b = add_to_trip("Candles")  # one-off
        services.check_off(a.id, now=T0)
        services.check_off(b.id, now=T0)
        services.finish_trip(a.trip_id, now=T0 + timedelta(hours=1))
        assert count(PurchaseHistory) == 2

    def test_one_off_leaves_active_lists_but_row_kept(self, app):
        """A bought one-off disappears from active lists but stays an Item."""
        trip_item = add_to_trip("Candles")
        services.check_off(trip_item.id, now=T0)
        services.finish_trip(trip_item.trip_id, now=T0)
        trip, to_buy, bought = services.get_trip_lists()
        assert (trip, to_buy, bought) == (None, [], [])
        assert services.get_pantry_rows() == []
        assert services.find_item_by_name("candles") is not None

    def test_finish_with_carry_over(self, app):
        """Unchecked items move to a brand-new active trip."""
        bought = add_to_trip("Milk")
        left = add_to_trip("Bread")
        left2 = add_to_trip("Eggs")
        services.check_off(bought.id, now=T0)
        old_trip_id = bought.trip_id

        message = services.finish_trip(old_trip_id, carry_over_unchecked=True,
                                       now=T0 + timedelta(hours=1))

        new_trip = services.get_active_trip()
        assert new_trip is not None
        assert new_trip.id != old_trip_id
        carried = sorted(ti.item_id for ti in new_trip.trip_items)
        assert carried == sorted([left.item_id, left2.item_id])
        assert all(not ti.is_checked for ti in new_trip.trip_items)
        assert "2 carried" in message
        # Old trip keeps its own rows (status changes, rows don't move).
        old_trip = db.session.get(Trip, old_trip_id)
        assert len(old_trip.trip_items) == 3

    def test_finish_without_carry_over(self, app):
        """Without carry-over, no new trip is started."""
        add_to_trip("Bread")
        trip = services.get_active_trip()
        message = services.finish_trip(trip.id, carry_over_unchecked=False, now=T0)
        assert services.get_active_trip() is None
        assert count(Trip) == 1
        assert "carried" not in message

    def test_finish_empty_trip(self, app):
        """Finishing a trip with no items works and records nothing."""
        trip_item = add_to_trip("Bread")
        services.remove_from_trip(trip_item.id)
        trip = services.get_active_trip()
        message = services.finish_trip(trip.id, now=T0)
        assert db.session.get(Trip, trip.id).status == TRIP_COMPLETED
        assert count(PurchaseHistory) == 0
        assert services.get_active_trip() is None
        assert "0 items" in message

    def test_finish_twice_is_safe(self, app):
        """Finishing the same trip twice doesn't crash or redo anything."""
        trip_item = add_to_trip("Bread")
        trip_id = trip_item.trip_id
        services.finish_trip(trip_id, carry_over_unchecked=True, now=T0)
        trips_after_first = count(Trip)
        trip_items_after_first = count(TripItem)

        message = services.finish_trip(trip_id, carry_over_unchecked=True,
                                       now=T0 + timedelta(hours=2))
        assert "already finished" in message
        assert count(Trip) == trips_after_first
        assert count(TripItem) == trip_items_after_first
        # completed_at isn't overwritten by the second request.
        assert db.session.get(Trip, trip_id).completed_at == T0

    def test_only_one_active_trip_after_finish(self, app):
        """Whatever happens, at most one trip is active."""
        add_to_trip("Bread")
        trip = services.get_active_trip()
        services.finish_trip(trip.id, carry_over_unchecked=True, now=T0)
        add_to_trip("Milk")
        active = Trip.query.filter_by(status=TRIP_ACTIVE).all()
        assert len(active) == 1

    def test_finish_unknown_trip(self, app):
        with pytest.raises(GroceryError):
            services.finish_trip(9999, now=T0)

    def test_message_pluralisation(self, app):
        """'1 item' vs '2 items' in the finish message."""
        a = add_to_trip("A")
        b = add_to_trip("B")
        services.check_off(a.id, now=T0)
        services.check_off(b.id, now=T0)
        message = services.finish_trip(a.trip_id, now=T0)
        assert "You bought 2 items." in message


# ---------------------------------------------------------------------------
# get_pantry_rows / get_trip_lists
# ---------------------------------------------------------------------------


class TestGetPantryRows:
    def test_empty_pantry(self, app):
        assert services.get_pantry_rows() == []

    def test_only_staples_sorted_case_insensitively(self, app):
        """Staples sorted A-Z ignoring case; one-off items left out."""
        for name in ["bread", "Apples", "cheese", "Bananas"]:
            add_staple(name)
        services.add_item("Candles", as_staple=False, add_to_trip=True)
        names = [row["item"].display_name for row in services.get_pantry_rows()]
        assert names == ["Apples", "Bananas", "bread", "cheese"]

    def test_statuses(self, app):
        """None when not on trip, 'needed' when on trip, 'bought' when checked."""
        add_staple("Apples")
        needed = add_to_trip("Bread", as_staple=True)
        bought = add_to_trip("Cheese", as_staple=True)
        services.check_off(bought.id, now=T0)
        statuses = {row["item"].display_name: row["trip_status"]
                    for row in services.get_pantry_rows()}
        assert statuses == {"Apples": None, "Bread": "needed", "Cheese": "bought"}
        assert needed is not None

    def test_statuses_reset_after_finish(self, app):
        """After finishing, every staple is available again."""
        bought = add_to_trip("Cheese", as_staple=True)
        services.check_off(bought.id, now=T0)
        services.finish_trip(bought.trip_id, now=T0)
        assert services.get_pantry_rows()[0]["trip_status"] is None


class TestGetTripLists:
    def test_no_active_trip(self, app):
        assert services.get_trip_lists() == (None, [], [])

    def test_to_buy_sorted_and_bought_newest_first(self, app):
        """To-buy is A-Z (ignoring case); bought is most recent first."""
        names = ["cherries", "Apples", "bread", "Dates", "eggs"]
        trip_items = {name: add_to_trip(name) for name in names}
        services.check_off(trip_items["Dates"].id, now=T0)
        services.check_off(trip_items["Apples"].id, now=T0 + timedelta(minutes=10))
        services.check_off(trip_items["eggs"].id, now=T0 + timedelta(minutes=5))

        trip, to_buy, bought = services.get_trip_lists()
        assert trip is not None
        assert [ti.item.display_name for ti in to_buy] == ["bread", "cherries"]
        assert [ti.item.display_name for ti in bought] == ["Apples", "eggs", "Dates"]

    def test_undo_moves_item_back_to_to_buy(self, app):
        trip_item = add_to_trip("Milk")
        services.check_off(trip_item.id, now=T0)
        services.undo_check_off(trip_item.id)
        _, to_buy, bought = services.get_trip_lists()
        assert [ti.id for ti in to_buy] == [trip_item.id]
        assert bought == []


# ---------------------------------------------------------------------------
# seed.py
# ---------------------------------------------------------------------------


class TestSeed:
    def test_seed_creates_sample_data(self, app):
        """10 staples and 3 stores."""
        seed.seed()
        assert Item.query.filter_by(is_staple=True).count() == 10
        assert count(Item) == 10
        assert count(Store) == 3

    def test_seed_twice_creates_no_duplicates(self, app):
        """Running seed again changes nothing."""
        seed.seed()
        counts = (count(Item), count(Store), count(AisleMapping))
        seed.seed()
        assert (count(Item), count(Store), count(AisleMapping)) == counts
        assert counts[0] == 10
        assert counts[1] == 3

    def test_two_freshway_locations_with_different_aisles(self, app):
        """Two FreshWay stores in the same chain, each with its own aisles."""
        seed.seed()
        freshways = Store.query.filter_by(chain_key="freshway").order_by(Store.id).all()
        assert len(freshways) == 2
        assert freshways[0].address != freshways[1].address

        milk = services.find_item_by_name("milk")
        aisles = [
            AisleMapping.query.filter_by(store_id=s.id, item_id=milk.id).one().aisle_number
            for s in freshways
        ]
        assert aisles[0] != aisles[1]
        for store in freshways:
            assert AisleMapping.query.filter_by(store_id=store.id).count() > 0

    def test_independent_store_uses_named_sections(self, app):
        """The independent store has no chain and no numbered aisles."""
        seed.seed()
        independent = Store.query.filter(Store.chain_key.is_(None)).all()
        assert len(independent) == 1
        mappings = AisleMapping.query.filter_by(store_id=independent[0].id).all()
        assert mappings
        assert all(m.aisle_number is None and m.section_label for m in mappings)

    def test_seed_does_not_duplicate_existing_user_item(self, app):
        """If 'milk' already exists, seeding reuses it rather than adding 'Milk'."""
        add_staple("milk")
        seed.seed()
        assert count(Item) == 10
        assert Item.query.filter_by(normalized_name="milk").count() == 1

    def test_seed_creates_no_trip_or_purchases(self, app):
        seed.seed()
        assert count(Trip) == 0
        assert count(PurchaseHistory) == 0


# ===========================================================================
# Stage 2 tests (autocomplete, category groups, progress, get_item)
# ===========================================================================


def suggestion_names(typed_text):
    """Just the display names suggest_items() returns, in order."""
    return [row["item"].display_name for row in services.suggest_items(typed_text)]


def add_one_off(name):
    """Add a one-off item (not a staple) without putting it on a trip."""
    item, _ = services.add_item(name, as_staple=False, add_to_trip=False)
    return item


def set_category(item, category):
    """Set an item's category straight in the database (any string)."""
    item.category = category
    db.session.commit()


class TestSuggestItems:
    def test_empty_text_gives_no_suggestions(self, app):
        add_staple("Milk")
        assert services.suggest_items("") == []

    def test_whitespace_only_gives_no_suggestions(self, app):
        add_staple("Milk")
        assert services.suggest_items("   \t ") == []

    def test_none_gives_no_suggestions(self, app):
        add_staple("Milk")
        assert services.suggest_items(None) == []

    def test_no_items_gives_no_suggestions(self, app):
        assert services.suggest_items("mi") == []

    def test_no_match_gives_no_suggestions(self, app):
        add_staple("Milk")
        assert services.suggest_items("xyz") == []

    def test_starts_with_comes_before_contains(self, app):
        """'mi' -> Milk and Mint first, then Hummus (contains 'mi' only later on)."""
        add_staple("Hummus")
        add_staple("Salami")
        add_staple("Milk")
        add_staple("Mint")
        names = suggestion_names("mi")
        assert names[:2] == ["Milk", "Mint"]
        assert set(names[2:]) == {"Salami"}  # "hummus" has no "mi"
        assert "Hummus" not in names

    def test_contains_matches_are_found(self, app):
        add_staple("Hummus")
        assert suggestion_names("mmu") == ["Hummus"]

    def test_prefix_group_and_contains_group_are_each_alphabetical(self, app):
        for name in ["Zucchini Milk", "Oat Milk", "Milk", "Milkshake"]:
            add_staple(name)
        assert suggestion_names("milk") == ["Milk", "Milkshake", "Oat Milk", "Zucchini Milk"]

    def test_case_insensitive(self, app):
        add_staple("Oat Milk")
        assert suggestion_names("OAT") == ["Oat Milk"]
        assert suggestion_names("oat") == ["Oat Milk"]
        assert suggestion_names("MiLk") == ["Oat Milk"]

    def test_extra_spaces_ignored(self, app):
        add_staple("Oat Milk")
        assert suggestion_names("  oat    m  ") == ["Oat Milk"]

    def test_unicode_case_insensitive(self, app):
        add_staple("Éclair")
        add_staple("Straße")
        assert suggestion_names("éCL") == ["Éclair"]
        assert suggestion_names("STRASSE") == ["Straße"]  # casefold: ß == ss

    def test_unicode_decomposed_accent_matches(self, app):
        """An 'é' typed as e + combining accent still matches."""
        add_staple("Café")
        assert suggestion_names("café") == ["Café"]

    def test_full_width_letters_match(self, app):
        add_staple("Milk")
        assert suggestion_names("ＭＩＬ") == ["Milk"]

    def test_emoji_name_can_be_suggested(self, app):
        add_staple("🍎 Apples")
        assert suggestion_names("🍎") == ["🍎 Apples"]

    def test_includes_past_one_offs_and_removed_staples(self, app):
        """Autocomplete covers staples AND past one-off items."""
        add_staple("Milk")
        add_one_off("Mints")
        removed = add_staple("Millet")
        services.remove_staple(removed.id)
        assert suggestion_names("mi") == ["Milk", "Millet", "Mints"]

    def test_includes_one_offs_from_a_finished_trip(self, app):
        trip_item = add_to_trip("Birthday Candles")
        services.finish_trip(trip_item.trip_id, carry_over_unchecked=False)
        assert suggestion_names("candle") == ["Birthday Candles"]

    def test_at_most_six_suggestions(self, app):
        for number in range(10):
            add_staple(f"Tea {number}")
        assert len(services.suggest_items("tea")) == 6
        assert services.MAX_SUGGESTIONS == 6

    def test_six_limit_keeps_prefix_matches_first(self, app):
        """With more than 6 matches, prefix matches fill the list first."""
        for number in range(4):
            add_staple(f"Green Tea {number}")  # contains "tea"
        for number in range(4):
            add_staple(f"Tea {number}")  # starts with "tea"
        names = suggestion_names("tea")
        assert len(names) == 6
        assert names[:4] == ["Tea 0", "Tea 1", "Tea 2", "Tea 3"]
        assert names[4:] == ["Green Tea 0", "Green Tea 1"]

    def test_each_item_suggested_only_once(self, app):
        """An item that starts with AND contains the text appears once."""
        add_staple("Tea Tea")
        assert suggestion_names("tea") == ["Tea Tea"]

    def test_percent_is_matched_literally(self, app):
        add_staple("Milk 2%")
        add_staple("Milk 20")
        assert suggestion_names("%") == ["Milk 2%"]
        assert suggestion_names("2%") == ["Milk 2%"]

    def test_underscore_is_matched_literally(self, app):
        add_staple("a_b")
        add_staple("axb")
        assert suggestion_names("a_") == ["a_b"]
        assert suggestion_names("_") == ["a_b"]

    def test_slash_is_matched_literally(self, app):
        """'/' is the escape character SQLAlchemy uses; it must still match itself."""
        add_staple("50/50 Juice")
        add_staple("5050 Bar")
        assert suggestion_names("50/") == ["50/50 Juice"]

    def test_trip_status_none_when_not_on_trip(self, app):
        add_staple("Milk")
        rows = services.suggest_items("milk")
        assert rows[0]["trip_status"] is None

    def test_trip_status_needed_when_on_trip(self, app):
        add_to_trip("Milk", as_staple=True)
        rows = services.suggest_items("milk")
        assert rows[0]["trip_status"] == "needed"

    def test_trip_status_bought_when_checked_off(self, app):
        trip_item = add_to_trip("Milk", as_staple=True)
        services.check_off(trip_item.id, now=T0)
        rows = services.suggest_items("milk")
        assert rows[0]["trip_status"] == "bought"

    def test_trip_status_none_after_trip_finished(self, app):
        trip_item = add_to_trip("Milk", as_staple=True)
        services.check_off(trip_item.id, now=T0)
        services.finish_trip(trip_item.trip_id)
        rows = services.suggest_items("milk")
        assert rows[0]["trip_status"] is None

    def test_returns_item_objects(self, app):
        milk = add_staple("Milk")
        rows = services.suggest_items("milk")
        assert rows[0]["item"].id == milk.id

    def test_suggesting_changes_nothing_in_the_database(self, app):
        add_staple("Milk")
        services.suggest_items("milk")
        services.suggest_items("brand new thing")
        assert count(Item) == 1
        assert count(Trip) == 0
        assert count(TripItem) == 0


class TestGroupByCategory:
    def test_empty_list_gives_no_groups(self, app):
        assert services.group_by_category([]) == []

    def test_default_order_of_categories(self, app):
        """Groups follow the fixed store order, not the order items were added."""
        added_in_this_order = ["Other", "Personal Care", "Household", "Drinks", "Snacks",
                               "Pantry", "Bakery", "Frozen", "Meat", "Dairy", "Produce"]
        for category in added_in_this_order:
            trip_item = add_to_trip(f"Thing in {category}")
            set_category(trip_item.item, category)
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        assert [name for name, _ in groups] == [
            "Produce", "Dairy", "Meat", "Frozen", "Bakery", "Pantry",
            "Snacks", "Drinks", "Household", "Personal Care", "Other",
        ]

    def test_empty_groups_hidden(self, app):
        set_category(add_to_trip("Milk").item, "Dairy")
        set_category(add_to_trip("Apples").item, "Produce")
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        assert [name for name, _ in groups] == ["Produce", "Dairy"]
        assert all(len(items) > 0 for _, items in groups)

    def test_new_items_go_under_other(self, app):
        add_to_trip("Something new")
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        assert [name for name, _ in groups] == ["Other"]

    def test_unknown_category_goes_under_other(self, app):
        set_category(add_to_trip("Lobster").item, "Seafood")
        set_category(add_to_trip("Mystery").item, "Other")
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        assert len(groups) == 1
        name, items = groups[0]
        assert name == "Other"
        assert [ti.item.display_name for ti in items] == ["Lobster", "Mystery"]

    def test_category_names_are_case_sensitive_lookup(self, app):
        """'dairy' (wrong case) is not a known category, so it is shown under Other
        rather than disappearing."""
        set_category(add_to_trip("Milk").item, "dairy")
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        assert [(name, len(items)) for name, items in groups] == [("Other", 1)]

    def test_items_keep_their_order_inside_a_group(self, app):
        for name in ["Cherries", "Apples", "Bananas"]:
            set_category(add_to_trip(name).item, "Produce")
        _, to_buy, _ = services.get_trip_lists()  # sorted A-Z
        groups = services.group_by_category(to_buy)
        assert [ti.item.display_name for ti in groups[0][1]] == ["Apples", "Bananas", "Cherries"]
        # And the input order is kept even when it is not alphabetical:
        reversed_groups = services.group_by_category(list(reversed(to_buy)))
        assert [ti.item.display_name for ti in reversed_groups[0][1]] == [
            "Cherries", "Bananas", "Apples"
        ]

    def test_every_item_appears_exactly_once(self, app):
        for name, category in [("Milk", "Dairy"), ("Bread", "Bakery"), ("Odd", "Weird"),
                               ("Soap", "Household"), ("Cheese", "Dairy")]:
            set_category(add_to_trip(name).item, category)
        _, to_buy, _ = services.get_trip_lists()
        groups = services.group_by_category(to_buy)
        grouped_ids = [ti.id for _, items in groups for ti in items]
        assert sorted(grouped_ids) == sorted(ti.id for ti in to_buy)


class TestTripProgress:
    def test_no_items(self, app):
        assert services.trip_progress([], []) == (0, 0, 0)

    def test_nothing_done_yet(self, app):
        assert services.trip_progress(["a", "b", "c"], []) == (0, 3, 0)

    def test_partly_done(self, app):
        assert services.trip_progress(["a", "b"], ["c", "d", "e"]) == (3, 5, 60)

    def test_all_done(self, app):
        assert services.trip_progress([], ["a", "b"]) == (2, 2, 100)

    def test_rounds_to_whole_percent(self, app):
        assert services.trip_progress(["a", "b"], ["c"]) == (1, 3, 33)
        assert services.trip_progress(["a"], ["b", "c"]) == (2, 3, 67)

    def test_percent_is_a_whole_number(self, app):
        _, _, percent = services.trip_progress(["a", "b"], ["c"])
        assert isinstance(percent, int)

    def test_matches_real_trip_counts(self, app):
        first = add_to_trip("Milk")
        add_to_trip("Bread")
        add_to_trip("Eggs")
        services.check_off(first.id, now=T0)
        _, to_buy, bought = services.get_trip_lists()
        assert services.trip_progress(to_buy, bought) == (1, 3, 33)


class TestGetItem:
    def test_returns_existing_item(self, app):
        milk = add_staple("Milk")
        assert services.get_item(milk.id).display_name == "Milk"

    def test_returns_one_off_item_too(self, app):
        mints = add_one_off("Mints")
        assert services.get_item(mints.id).id == mints.id

    @pytest.mark.parametrize("bad_id", [None, 0, -1, 999, 2**63, 2**80])
    def test_missing_item_raises_friendly_error(self, app, bad_id):
        with pytest.raises(GroceryError, match="no longer exists"):
            services.get_item(bad_id)
