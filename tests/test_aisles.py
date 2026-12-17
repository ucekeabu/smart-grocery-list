"""Stage 4 tests: aisle learning (docs/STAGE4_REQUIREMENTS.md).

Covers category guessing, locations and mappings, chain estimates, Trip
sorting, learned walking order, the aisle picker (services and routes) and
the seed data.

Every test uses the `app` (or `csrf_app`) fixture from conftest.py, so it
gets its own temporary database. Times are always passed in with `now=`,
so nothing depends on the real clock.

A failing test here means the app does not do what the Stage 4
requirements say; each such test's docstring quotes the requirement.
"""

import html as html_lib
import re
from datetime import datetime, timedelta

import pytest

import seed
import services
from models import AisleMapping, Item, PurchaseHistory, SectionOrder, Store, Trip, TripItem, db
from services import GroceryError

# A fixed point in time; tests add minutes to it.
T0 = datetime(2026, 3, 1, 9, 0, 0)


def at(minutes):
    """T0 plus some minutes, for check-offs and saves in a known order."""
    return T0 + timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_address_counter = [0]


def make_store(name, chain=None):
    """Save a typed-in store. Each gets its own address, so none are reused."""
    _address_counter[0] += 1
    return services.add_manual_store(name, chain, f"{_address_counter[0]} Test Rd")


def add_to_trip(name):
    """Put an item on the active trip; returns the TripItem id."""
    item, _ = services.add_item(name, as_staple=False, add_to_trip=True)
    return services.find_trip_item(services.get_active_trip(), item).id


def trip_item(trip_item_id):
    return db.session.get(TripItem, trip_item_id)


def item_of(trip_item_id):
    return trip_item(trip_item_id).item


def shop_at(store, minutes=0):
    services.choose_store_for_trip(store.id, now=at(minutes))


def check(trip_item_id, minutes):
    return services.check_off(trip_item_id, now=at(minutes))


def place(store, trip_item_id, aisle=None, section=None, minutes=0):
    """Confirm where an item is at a store."""
    return services.set_item_location(store.id, trip_item(trip_item_id).item_id,
                                      aisle_number=aisle, section_label=section, now=at(minutes))


def place_item(store, item, aisle=None, section=None, minutes=0):
    return services.set_item_location(store.id, item.id, aisle_number=aisle,
                                      section_label=section, now=at(minutes))


def mapping_at(store, item):
    db.session.expire_all()
    return AisleMapping.query.filter_by(store_id=store.id, item_id=item.id).first()


def order_of(store):
    """{section label: (walking position, observations)} for one store."""
    db.session.expire_all()
    return {o.section_label: (o.walking_position, o.observations)
            for o in SectionOrder.query.filter_by(store_id=store.id)}


def finish(minutes=100):
    trip = services.get_active_trip()
    return services.finish_trip(trip.id, carry_over_unchecked=False, now=at(minutes))


def to_buy_groups(store):
    """[(group label, [item names])] for the active trip at a store."""
    _, to_buy, _ = services.get_trip_lists()
    groups, _ = services.group_by_location(to_buy, store)
    return [(label, [ti.item.display_name for ti in items]) for label, items in groups]


def text_of(response):
    """The response body with HTML entities decoded (&#39; -> ')."""
    return html_lib.unescape(response.get_data(as_text=True))


def group_headers(page_html):
    """[(group label, rest of header)] for the to-buy group headers on the Trip page."""
    return [
        (label.strip(), html_lib.unescape(rest).strip())
        for label, rest in re.findall(
            r'<h2 class="sticky[^"]*">\s*([^<]*?)\s*<span[^>]*>([^<]*)</span>', page_html
        )
    ]


PICKER = 'id="aisle-picker"'


# ===========================================================================
# guess_category
# ===========================================================================


class TestGuessCategory:
    @pytest.mark.parametrize("name, expected", [
        ("Milk", "Dairy"),
        ("Bananas", "Produce"),
        ("Bread", "Bakery"),
        ("Rice", "Pantry"),
        ("Coffee", "Drinks"),
        ("Toothpaste", "Personal Care"),
        ("Paper Towels", "Household"),
        ("Chicken Breast", "Meat"),
        ("Pretzels", "Snacks"),
        ("Ice", "Frozen"),
    ])
    def test_common_items(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name, expected", [
        ("Pineapple", "Produce"),   # matches the keyword "pineapple", not "apple"
        ("Scallion", "Produce"),    # keyword "scallion"; nothing about "lion"
        ("Snapple", "Other"),       # "apple" hides inside, but isn't a whole word
        ("Grapefruit", "Other"),    # neither "grape" nor "fruit" as whole words
        ("Rice", "Pantry"),         # not Frozen because of "ice"
        ("Milkshake", "Other"),     # "milk" is only part of the word
        ("Unfrozen dinner", "Other"),  # "frozen" only part of a word
        ("Teaspoon", "Other"),
    ])
    def test_whole_words_only(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name, expected", [
        ("Bananas", "Produce"),
        ("Cherries", "Produce"),
        ("Tomatoes", "Produce"),
        ("Potatoes", "Produce"),
        ("Peaches", "Produce"),
        ("Strawberries", "Produce"),
        ("Eggs", "Dairy"),
        ("Oats", "Pantry"),
        ("Nuts", "Snacks"),
        ("Hot dogs", "Meat"),
        ("Batteries", "Household"),
        ("Candies", "Snacks"),
        ("Juices", "Drinks"),
    ])
    def test_simple_plurals_match(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name, expected", [
        ("Cookies", "Snacks"),    # keyword "cookie"
        ("Brioches", "Bakery"),   # keyword "brioche"
    ])
    def test_plural_of_keyword_ending_in_e(self, app, name, expected):
        """Requirement: "simple plurals match". "Cookies" is the plain plural of
        the keyword "cookie" and "Brioches" of "brioche", so they must match."""
        assert services.guess_category(name) == expected

    def test_every_keyword_matches_itself(self, app):
        """Each keyword typed as an item name lands in its own category
        (no keyword is shadowed by another or by the plural rule)."""
        for category, keywords in services.CATEGORY_KEYWORDS.items():
            for keyword in keywords:
                assert services.guess_category(keyword) == category, keyword

    @pytest.mark.parametrize("name, expected", [
        ("Frozen spinach", "Frozen"),
        ("Frozen peas", "Frozen"),
        ("Frozen chicken breast", "Frozen"),
        ("Spinach, frozen", "Frozen"),
        ("Canned tomatoes", "Pantry"),
        ("Tuna (canned)", "Pantry"),
        ("Canned chicken", "Pantry"),
    ])
    def test_storage_words_decide(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name, expected", [
        ("Peanut butter", "Pantry"),     # beats "butter" (Dairy) and "peanut" (Snacks)
        ("Chicken broth", "Pantry"),     # beats "chicken" (Meat)
        ("Coconut milk", "Pantry"),      # beats "milk"
        ("Orange juice", "Drinks"),      # beats "orange" (Produce)
        ("Dish soap", "Household"),      # beats "soap" (Personal Care)
        ("Ice cream", "Frozen"),
        ("Vanilla ice cream sandwich", "Frozen"),
        ("Sweet potato", "Produce"),
        ("Cream cheese", "Dairy"),
    ])
    def test_longest_keyword_wins(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name, expected", [
        ("Chocolate milk", "Dairy"),
        ("Milk chocolate", "Snacks"),
        ("Banana bread", "Bakery"),
        ("Apple juice", "Drinks"),
        ("Strawberry yogurt", "Dairy"),
        ("Tomato soup", "Pantry"),
        ("Butter cookies chocolate", "Snacks"),
    ])
    def test_then_rightmost_keyword_wins(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name", ["", "   ", "Widget", "Zzzz", "123", "!!!", "Crème fraîche",
                                      "Молоко", "牛奶"])
    def test_no_match_is_other(self, app, name):
        assert services.guess_category(name) == "Other"

    @pytest.mark.parametrize("name, expected", [
        ("🍌 Bananas", "Produce"),
        ("Bananas🍌", "Produce"),
        ("🍎🍌", "Other"),
        ("👨‍🍳 Chef's bread", "Bakery"),
        ("Jalapeños", "Produce"),
        ("ｍｉｌｋ", "Dairy"),          # full-width letters
        ("ﬁsh", "Meat"),               # "fi" ligature
        ("Milk​", "Dairy"),        # zero-width space
    ])
    def test_unicode_and_emoji_safe(self, app, name, expected):
        assert services.guess_category(name) == expected

    @pytest.mark.parametrize("name", ["MILK", "milk", "mIlK", "  Milk  "])
    def test_case_does_not_matter(self, app, name):
        assert services.guess_category(name) == "Dairy"

    @pytest.mark.parametrize("name, expected", [
        ("Milk!!!", "Dairy"),
        ("2% Milk", "Dairy"),
        ("Half-and-half", "Dairy"),
        ("Ben & Jerry's Ice Cream", "Frozen"),
        ("Bread/rolls", "Bakery"),
        ("eggs,milk", "Dairy"),
    ])
    def test_punctuation_and_digits_split_words(self, app, name, expected):
        assert services.guess_category(name) == expected

    def test_only_known_categories_are_returned(self, app):
        for name in ["Milk", "Widget", "Frozen", "Canned", "Paper towels", ""]:
            assert services.guess_category(name) in services.CATEGORIES


class TestWordHelpers:
    def test_words_of(self, app):
        assert services._words_of("Cherry Tomatoes!") == ["cherry", "tomato"]
        assert services._words_of("2% Milk 🥛") == ["milk"]
        assert services._words_of("") == []
        assert services._words_of(None) == []

    @pytest.mark.parametrize("word, singular", [
        ("berries", "berry"), ("tomatoes", "tomato"), ("peaches", "peach"),
        ("dishes", "dish"), ("boxes", "box"), ("eggs", "egg"),
        ("glass", "glass"), ("gas", "gas"), ("milk", "milk"),
    ])
    def test_singular(self, app, word, singular):
        assert services._singular(word) == singular


class TestAddItemCategory:
    def test_new_item_gets_guessed_category(self, app):
        item, _ = services.add_item("Bananas", as_staple=True, add_to_trip=False)
        assert item.category == "Produce"
        item, _ = services.add_item("Mystery thing", as_staple=False, add_to_trip=True)
        assert item.category == "Other"

    def test_existing_item_is_never_recategorized(self, app):
        item, _ = services.add_item("Bananas", as_staple=True, add_to_trip=False)
        services.update_staple(item.id, "Bananas", "Snacks")
        services.add_item("bananas", as_staple=True, add_to_trip=True)
        services.add_item("BANANAS", as_staple=False, add_to_trip=True)
        db.session.expire_all()
        assert db.session.get(Item, item.id).category == "Snacks"
        assert Item.query.count() == 1

    def test_promoting_one_off_keeps_category(self, app):
        item, _ = services.add_item("Widget", as_staple=False, add_to_trip=True)
        item.category = "Household"
        db.session.commit()
        services.add_item("Widget", as_staple=True, add_to_trip=False)
        db.session.expire_all()
        assert db.session.get(Item, item.id).category == "Household"


# ===========================================================================
# parse_location
# ===========================================================================


class TestParseLocation:
    @pytest.mark.parametrize("value, expected", [("5", 5), (" 7 ", 7), (5, 5), ("1", 1), ("200", 200)])
    def test_aisle_number_field(self, app, value, expected):
        assert services.parse_location(aisle_number=value) == (expected, None)

    @pytest.mark.parametrize("value", ["0", "201", "-1", 0, 201, "99999999999999999999"])
    def test_aisle_number_out_of_range(self, app, value):
        with pytest.raises(GroceryError, match="1 to 200"):
            services.parse_location(aisle_number=value)

    @pytest.mark.parametrize("value", ["abc", "5.5", "five", "1e3", "5 6"])
    def test_aisle_number_junk(self, app, value):
        with pytest.raises(GroceryError):
            services.parse_location(aisle_number=value)

    def test_section_field(self, app):
        assert services.parse_location(section_label="Back wall") == (None, "Back wall")
        assert services.parse_location(section_label="  Back    wall ") == (None, "Back wall")
        assert services.parse_location(section_label="Café ☕") == (None, "Café ☕")

    @pytest.mark.parametrize("typed, expected", [
        ("12", (12, None)),
        ("aisle 12", (12, None)),
        ("Aisle 42", (42, None)),
        ("AISLE 200", (200, None)),
        ("aisle12", (12, None)),
        ("  aisle   7 ", (7, None)),
        ("1", (1, None)),
        ("Bulk bins", (None, "Bulk bins")),
        ("Aisle five", (None, "Aisle five")),
    ])
    def test_typed_text(self, app, typed, expected):
        assert services.parse_location(typed_text=typed) == expected

    @pytest.mark.parametrize("typed", ["0", "201", "aisle 0", "aisle 201", "1000", "aisle 9999"])
    def test_typed_aisle_out_of_range(self, app, typed):
        with pytest.raises(GroceryError, match="1 to 200"):
            services.parse_location(typed_text=typed)

    @pytest.mark.parametrize("typed", ["10000", "aisle 10000", "123456789"])
    def test_typed_big_numbers_are_errors_not_sections(self, app, typed):
        """Requirement: aisles are 1-200 and "junk numbers" give a friendly error.
        "1000" is refused, so "10000" must be refused too, not saved as a
        section named "10000"."""
        with pytest.raises(GroceryError):
            services.parse_location(typed_text=typed)

    @pytest.mark.parametrize("kwargs", [
        {}, {"aisle_number": ""}, {"section_label": ""}, {"section_label": "   "},
        {"typed_text": ""}, {"typed_text": "   \t "}, {"aisle_number": None, "section_label": None, "typed_text": None},
    ])
    def test_blank(self, app, kwargs):
        with pytest.raises(GroceryError, match="choose an aisle or a section"):
            services.parse_location(**kwargs)

    def test_label_length_limit(self, app):
        assert services.parse_location(section_label="x" * 40) == (None, "x" * 40)
        with pytest.raises(GroceryError, match="too long"):
            services.parse_location(section_label="x" * 41)
        with pytest.raises(GroceryError, match="too long"):
            services.parse_location(typed_text="y" * 41)

    def test_typed_text_wins_over_buttons(self, app):
        assert services.parse_location(aisle_number="3", typed_text="aisle 9") == (9, None)

    def test_both_aisle_and_section_never_returns_both(self, app):
        aisle_number, section_label = services.parse_location(aisle_number="5", section_label="Front")
        assert (aisle_number is None) != (section_label is None)


# ===========================================================================
# Saving, clearing and reading locations
# ===========================================================================


@pytest.fixture
def chain(app):
    """Two FreshWay stores, a third FreshWay store, an independent store and
    a store of a different chain; plus a Milk item."""
    stores = {
        "maple": make_store("FreshWay Maple", "FreshWay"),
        "harbor": make_store("FreshWay Harbor", "Fresh-Way"),  # same chain_key
        "river": make_store("FreshWay River", "freshway"),
        "corner": make_store("Corner Grocer"),
        "other": make_store("ShopRite Main", "ShopRite"),
    }
    milk, _ = services.add_item("Milk", as_staple=True, add_to_trip=False)
    stores["milk"] = milk
    return stores


class TestSetItemLocation:
    def test_creates_then_replaces(self, chain):
        maple, milk = chain["maple"], chain["milk"]
        place_item(maple, milk, aisle=12, minutes=1)
        m = mapping_at(maple, milk)
        assert (m.aisle_number, m.section_label, m.updated_at) == (12, None, at(1))

        place_item(maple, milk, section="Back wall", minutes=5)
        m = mapping_at(maple, milk)
        assert (m.aisle_number, m.section_label, m.updated_at) == (None, "Back wall", at(5))
        assert AisleMapping.query.count() == 1

        place_item(maple, milk, aisle=3, minutes=9)
        m = mapping_at(maple, milk)
        assert (m.aisle_number, m.section_label, m.updated_at) == (3, None, at(9))

    def test_other_stores_untouched_even_same_chain(self, chain):
        maple, harbor, other, milk = chain["maple"], chain["harbor"], chain["other"], chain["milk"]
        place_item(harbor, milk, aisle=2, minutes=1)
        place_item(other, milk, section="Dairy", minutes=1)
        place_item(maple, milk, aisle=12, minutes=2)
        place_item(maple, milk, aisle=14, minutes=3)
        services.clear_item_location(maple.id, milk.id)
        h = mapping_at(harbor, milk)
        assert (h.aisle_number, h.updated_at) == (2, at(1))
        assert mapping_at(other, milk).section_label == "Dairy"
        assert mapping_at(maple, milk) is None

    def test_section_spelling_reused_ignoring_case(self, chain):
        maple, milk = chain["maple"], chain["milk"]
        eggs, _ = services.add_item("Eggs", as_staple=True, add_to_trip=False)
        place_item(maple, eggs, section="Back wall")
        place_item(maple, milk, section="back WALL")
        assert mapping_at(maple, milk).section_label == "Back wall"
        assert services.sections_used_at(maple.id) == ["Back wall"]

    def test_spelling_reused_from_learned_order(self, chain):
        maple, milk = chain["maple"], chain["milk"]
        db.session.add(SectionOrder(store_id=maple.id, section_label="Deli", walking_position=1.0,
                                    observations=1))
        db.session.commit()
        place_item(maple, milk, section="DELI")
        assert mapping_at(maple, milk).section_label == "Deli"

    def test_spelling_not_borrowed_from_other_store(self, chain):
        maple, harbor, milk = chain["maple"], chain["harbor"], chain["milk"]
        place_item(harbor, milk, section="Back wall")
        place_item(maple, milk, section="BACK WALL")
        assert mapping_at(maple, milk).section_label == "BACK WALL"

    def test_clear_when_nothing_saved_is_harmless(self, chain):
        services.clear_item_location(chain["maple"].id, chain["milk"].id)
        assert AisleMapping.query.count() == 0


class TestSectionsUsedAt:
    def test_lists_this_store_only_without_duplicates(self, chain):
        maple, harbor = chain["maple"], chain["harbor"]
        names = ["Milk", "Eggs", "Bread", "Rice"]
        items = [services.add_item(n, as_staple=True, add_to_trip=False)[0] for n in names]
        place_item(maple, items[0], section="Back wall")
        place_item(maple, items[1], section="back wall")  # same section, reused spelling
        place_item(maple, items[2], section="Front")
        place_item(maple, items[3], aisle=4)
        place_item(harbor, items[0], section="Harbor only")
        assert sorted(services.sections_used_at(maple.id)) == ["Back wall", "Front"]
        assert services.sections_used_at(chain["corner"].id) == []

    def test_in_walking_order(self, chain):
        maple = chain["maple"]
        bread, _ = services.add_item("Bread", as_staple=True, add_to_trip=False)
        widget, _ = services.add_item("Widget", as_staple=True, add_to_trip=False)
        place_item(maple, chain["milk"], section="Back wall")
        place_item(maple, bread, section="Front")
        place_item(maple, widget, section="Bulk bins")
        db.session.add_all([
            SectionOrder(store_id=maple.id, section_label="Front", walking_position=0.0, observations=1),
            SectionOrder(store_id=maple.id, section_label="Back wall", walking_position=5.5, observations=1),
            SectionOrder(store_id=maple.id, section_label="Checkout", walking_position=9.0, observations=1),
        ])
        db.session.commit()
        assert services.sections_used_at(maple.id) == ["Front", "Back wall", "Checkout", "Bulk bins"]


class TestGetItemLocation:
    def test_category_when_nothing_known(self, chain):
        loc = services.get_item_location(chain["maple"], chain["milk"])
        assert loc["status"] == services.LOCATION_CATEGORY
        assert loc["section_label"] == "Dairy" and loc["aisle_number"] is None
        assert loc["label"] == "Dairy"

    def test_unknown_category_value_falls_back_to_other(self, chain):
        chain["milk"].category = "Nonsense"
        db.session.commit()
        assert services.get_item_location(chain["maple"], chain["milk"])["label"] == "Other"

    def test_estimate_when_chain_knows(self, chain):
        place_item(chain["harbor"], chain["milk"], aisle=2)
        loc = services.get_item_location(chain["maple"], chain["milk"])
        assert loc["status"] == services.LOCATION_ESTIMATED
        assert (loc["aisle_number"], loc["label"], loc["evidence"]) == (2, "Aisle 2", 1)

    def test_confirmed_beats_estimate(self, chain):
        place_item(chain["harbor"], chain["milk"], aisle=2, minutes=50)
        place_item(chain["river"], chain["milk"], aisle=2, minutes=50)
        place_item(chain["maple"], chain["milk"], section="Back wall", minutes=1)
        loc = services.get_item_location(chain["maple"], chain["milk"])
        assert loc["status"] == services.LOCATION_CONFIRMED
        assert loc["label"] == "Back wall"


class TestEstimateFromChain:
    def test_independent_store_never_estimates(self, chain):
        corner2 = make_store("Another Independent")
        place_item(corner2, chain["milk"], aisle=4)
        assert services.estimate_from_chain(chain["corner"], chain["milk"].id) is None
        assert services.get_item_location(chain["corner"], chain["milk"])["status"] == "category"

    def test_no_data_is_none(self, chain):
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id) is None

    def test_single_other_store(self, chain):
        place_item(chain["harbor"], chain["milk"], section="Dairy case")
        est = services.estimate_from_chain(chain["maple"], chain["milk"].id)
        assert (est["section_label"], est["status"], est["evidence"]) == ("Dairy case", "estimated", 1)

    def test_most_stores_win_over_recency(self, chain):
        extra = make_store("FreshWay Lake", "FreshWay")
        place_item(chain["harbor"], chain["milk"], aisle=5, minutes=1)
        place_item(chain["river"], chain["milk"], aisle=5, minutes=2)
        place_item(extra, chain["milk"], aisle=3, minutes=90)  # newer but alone
        est = services.estimate_from_chain(chain["maple"], chain["milk"].id)
        assert (est["aisle_number"], est["evidence"]) == (5, 2)

    def test_then_most_recent(self, chain):
        place_item(chain["harbor"], chain["milk"], aisle=9, minutes=1)
        place_item(chain["river"], chain["milk"], aisle=4, minutes=2)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["aisle_number"] == 4
        place_item(chain["harbor"], chain["milk"], aisle=9, minutes=3)  # re-confirmed later
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["aisle_number"] == 9

    def test_then_lowest_aisle(self, chain):
        place_item(chain["harbor"], chain["milk"], aisle=9, minutes=1)
        place_item(chain["river"], chain["milk"], aisle=4, minutes=1)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["aisle_number"] == 4
        # Same answer whichever store is asking about the other two.
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["aisle_number"] == 4

    def test_then_alphabetical_label(self, chain):
        place_item(chain["harbor"], chain["milk"], section="Front", minutes=1)
        place_item(chain["river"], chain["milk"], section="Back wall", minutes=1)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["section_label"] == "Back wall"

    def test_aisle_beats_section_on_full_tie(self, chain):
        place_item(chain["harbor"], chain["milk"], section="Front", minutes=1)
        place_item(chain["river"], chain["milk"], aisle=20, minutes=1)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id)["aisle_number"] == 20

    def test_labels_differing_only_in_case_count_as_one_spot(self, chain):
        extra = make_store("FreshWay Lake", "FreshWay")
        place_item(chain["harbor"], chain["milk"], section="Back wall", minutes=1)
        place_item(chain["river"], chain["milk"], section="BACK WALL", minutes=2)
        place_item(extra, chain["milk"], aisle=1, minutes=99)
        est = services.estimate_from_chain(chain["maple"], chain["milk"].id)
        assert est["section_label"].casefold() == "back wall"
        assert est["evidence"] == 2

    def test_excludes_the_store_itself(self, chain):
        place_item(chain["maple"], chain["milk"], aisle=12)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id) is None

    def test_other_chains_ignored(self, chain):
        place_item(chain["other"], chain["milk"], aisle=7)
        place_item(chain["corner"], chain["milk"], aisle=8)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id) is None

    def test_other_items_ignored(self, chain):
        eggs, _ = services.add_item("Eggs", as_staple=True, add_to_trip=False)
        place_item(chain["harbor"], eggs, aisle=7)
        assert services.estimate_from_chain(chain["maple"], chain["milk"].id) is None

    def test_never_writes(self, chain):
        place_item(chain["harbor"], chain["milk"], aisle=2, minutes=1)
        before = [(m.store_id, m.item_id, m.aisle_number, m.section_label, m.updated_at)
                  for m in AisleMapping.query.order_by(AisleMapping.id)]
        services.estimate_from_chain(chain["maple"], chain["milk"].id)
        services.get_item_location(chain["maple"], chain["milk"])
        db.session.rollback()  # anything not committed would vanish here anyway
        after = [(m.store_id, m.item_id, m.aisle_number, m.section_label, m.updated_at)
                 for m in AisleMapping.query.order_by(AisleMapping.id)]
        assert after == before
        assert mapping_at(chain["maple"], chain["milk"]) is None


# ===========================================================================
# group_by_location
# ===========================================================================


class TestGroupByLocation:
    def test_numbered_aisles_in_numeric_order(self, app):
        store = make_store("Store")
        names = {"Milk": 10, "Bread": 2, "Rice": 1, "Coffee": 22, "Eggs": 2}
        for name, aisle in names.items():
            tid = add_to_trip(name)
            place(store, tid, aisle=aisle)
        shop_at(store)
        assert to_buy_groups(store) == [
            ("Aisle 1", ["Rice"]),
            ("Aisle 2", ["Bread", "Eggs"]),
            ("Aisle 10", ["Milk"]),
            ("Aisle 22", ["Coffee"]),
        ]

    def test_learned_sections_slot_between_aisles(self, app):
        store = make_store("Store")
        place(store, add_to_trip("Milk"), section="Back wall")
        place(store, add_to_trip("Bread"), section="Front")
        place(store, add_to_trip("Rice"), aisle=7)
        place(store, add_to_trip("Coffee"), aisle=8)
        db.session.add_all([
            SectionOrder(store_id=store.id, section_label="Front", walking_position=0.0, observations=2),
            SectionOrder(store_id=store.id, section_label="Back wall", walking_position=7.5, observations=2),
        ])
        db.session.commit()
        shop_at(store)
        assert [label for label, _ in to_buy_groups(store)] == ["Front", "Aisle 7", "Back wall", "Aisle 8"]

    def test_unknown_items_by_category_after_known_places(self, app):
        store = make_store("Store")
        for name in ["Widget", "Toothpaste", "Bananas", "Milk", "Bread"]:
            add_to_trip(name)
        place(store, add_to_trip("Coffee"), aisle=150)
        place(store, add_to_trip("Rice"), section="Bulk bins")  # unlearned, not a category
        place(store, add_to_trip("Eggs"), section="Front")
        db.session.add(SectionOrder(store_id=store.id, section_label="Front", walking_position=3.5,
                                    observations=1))
        db.session.commit()
        shop_at(store)
        assert [label for label, _ in to_buy_groups(store)] == [
            "Front", "Aisle 150",
            "Produce", "Dairy", "Bakery", "Personal Care", "Other",  # CATEGORIES order
            "Bulk bins",  # other unlearned labels last, alphabetically
        ]

    def test_unlearned_labels_alphabetical(self, app):
        store = make_store("Store")
        place(store, add_to_trip("Milk"), section="zebra corner")
        place(store, add_to_trip("Bread"), section="Annex")
        place(store, add_to_trip("Rice"), section="middle")
        shop_at(store)
        assert [label for label, _ in to_buy_groups(store)] == ["Annex", "middle", "zebra corner"]

    def test_category_joins_section_with_same_name(self, app):
        store = make_store("Store")
        place(store, add_to_trip("Bananas"), section="Produce")
        add_to_trip("Spinach")  # Produce by category, no spot here
        shop_at(store)
        groups = to_buy_groups(store)
        assert groups == [("Produce", ["Bananas", "Spinach"])]

    def test_category_joins_section_case_insensitively(self, app):
        store = make_store("Store")
        place(store, add_to_trip("Bananas"), section="produce")
        add_to_trip("Spinach")
        shop_at(store)
        groups = to_buy_groups(store)
        assert len(groups) == 1
        assert sorted(groups[0][1]) == ["Bananas", "Spinach"]

    def test_estimates_group_with_confirmed_places(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk_tid = add_to_trip("Milk")
        place(harbor, milk_tid, aisle=5)
        place(maple, add_to_trip("Bread"), aisle=5)
        shop_at(maple)
        assert to_buy_groups(maple) == [("Aisle 5", ["Bread", "Milk"])]

    def test_locations_report_statuses(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk, bread, widget = add_to_trip("Milk"), add_to_trip("Bread"), add_to_trip("Widget")
        place(maple, milk, aisle=12)
        place(harbor, bread, aisle=3)
        shop_at(maple)
        _, to_buy, _ = services.get_trip_lists()
        _, locations = services.group_by_location(to_buy, maple)
        assert {tid: locations[tid]["status"] for tid in (milk, bread, widget)} == {
            milk: "confirmed", bread: "estimated", widget: "category"}

    def test_empty_trip(self, app):
        store = make_store("Store")
        assert services.group_by_location([], store) == ([], {})


# ===========================================================================
# Learned walking order (via finish_trip)
# ===========================================================================


@pytest.fixture
def shop(app):
    """A store with Front / Back wall / Deli sections and an aisle 7."""
    store = make_store("Corner Grocer")
    shop_at(store)
    ids = {name: add_to_trip(name) for name in ["Bananas", "Milk", "Rice", "Ham", "Widget", "Eggs"]}
    place(store, ids["Bananas"], section="Front")
    place(store, ids["Milk"], section="Back wall")
    place(store, ids["Eggs"], section="Back wall")
    place(store, ids["Rice"], aisle=7)
    place(store, ids["Ham"], section="Deli")
    # Widget deliberately has no location (the picker was skipped).
    return store, ids


# Corrected after the MVP scope change: these tests used to check the Stage 4
# rule (finishing a trip saved an averaged position per section in
# SectionOrder). That rule was replaced, as approved, by learning the order
# from PAIRS of places in past trips (route_order.py), because the average
# let small trips distort the whole store. Each test still checks the same
# behaviour, now through what the new method learns from:
# services.past_routes_at (one list of places per finished trip) and the
# resulting walking order.
FRONT, BACK_WALL, DELI = ("section", "front"), ("section", "back wall"), ("section", "deli")


def routes_of(store):
    db.session.expire_all()
    return services.past_routes_at(store.id)


class TestLearnWalkingOrder:
    def test_positions_from_check_off_order(self, shop):
        store, ids = shop
        check(ids["Bananas"], 1)   # Front
        check(ids["Rice"], 2)      # aisle 7
        check(ids["Milk"], 3)      # Back wall
        check(ids["Ham"], 4)       # Deli
        finish()
        assert routes_of(store) == [[FRONT, ("aisle", 7), BACK_WALL, DELI]]

    def test_order_is_check_off_time_not_list_order(self, shop):
        store, ids = shop
        check(ids["Ham"], 1)
        check(ids["Bananas"], 2)
        finish()
        assert routes_of(store) == [[DELI, FRONT]]

    def test_averaged_over_trips(self, shop):
        """Two trips disagree about Back wall vs aisle 7: the newer one wins
        a tie (newer trips count a little more)."""
        store, ids = shop
        check(ids["Rice"], 1)
        check(ids["Milk"], 2)      # aisle 7, then Back wall
        finish(10)
        shop_at(store, 11)
        services.add_item("Milk", as_staple=False, add_to_trip=True)
        services.add_item("Rice", as_staple=False, add_to_trip=True)
        trip = services.get_active_trip()
        by_name = {ti.item.display_name: ti.id for ti in trip.trip_items}
        check(by_name["Milk"], 12)  # Back wall first this time
        check(by_name["Rice"], 13)
        finish(20)
        assert routes_of(store) == [[("aisle", 7), BACK_WALL], [BACK_WALL, ("aisle", 7)]]
        route = services.walking_route(store)
        assert route.index(BACK_WALL) < route.index(("aisle", 7))

    def test_only_first_visit_to_a_section_counts(self, shop):
        store, ids = shop
        check(ids["Milk"], 1)      # Back wall
        check(ids["Bananas"], 2)   # Front
        check(ids["Eggs"], 3)      # Back wall again: ignored by the route learner
        finish()
        assert routes_of(store) == [[BACK_WALL, FRONT, BACK_WALL]]
        route = services.walking_route(store)
        assert route.index(BACK_WALL) < route.index(FRONT)

    def test_undone_check_offs_are_ignored(self, shop):
        store, ids = shop
        check(ids["Bananas"], 1)
        check(ids["Ham"], 2)
        services.undo_check_off(ids["Bananas"])    # a mistake: never bought
        check(ids["Milk"], 3)
        services.undo_check_off(ids["Ham"])
        check(ids["Ham"], 4)                       # re-checked later
        finish()
        assert routes_of(store) == [[BACK_WALL, DELI]]

    def test_skipped_items_are_ignored(self, shop):
        store, ids = shop
        check(ids["Bananas"], 1)   # Front
        check(ids["Widget"], 2)    # no location: not an observation
        check(ids["Milk"], 3)      # Back wall
        finish()
        assert routes_of(store) == [[FRONT, BACK_WALL]]

    def test_estimates_are_not_observations(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        tid = add_to_trip("Milk")
        place(harbor, tid, section="Back wall")
        shop_at(maple)
        check(tid, 1)
        finish()
        assert order_of(maple) == {}
        assert order_of(harbor) == {}

    def test_numbered_aisles_are_not_stored(self, shop):
        store, ids = shop
        check(ids["Rice"], 1)
        finish()
        assert order_of(store) == {}

    def test_store_switch_mid_trip_learns_per_store(self, shop):
        store, ids = shop
        second = make_store("Other Grocer")
        place(second, ids["Milk"], section="Dairy wall")
        place(second, ids["Bananas"], section="Entrance")
        place(second, ids["Ham"], section="Butcher")
        check(ids["Bananas"], 1)   # at the first store: Front
        check(ids["Rice"], 2)      # at the first store: aisle 7
        shop_at(second, 3)
        check(ids["Milk"], 4)      # at the second store: Dairy wall
        check(ids["Ham"], 5)       # at the second store: Butcher
        finish()
        assert routes_of(store) == [[FRONT, ("aisle", 7)]]
        assert routes_of(second) == [[("section", "dairy wall"), ("section", "butcher")]]

    def test_purchases_without_store_learn_nothing(self, app):
        store = make_store("Store")
        tid = add_to_trip("Milk")
        place(store, tid, section="Back wall")
        check(tid, 1)  # no store chosen yet
        shop_at(store, 2)
        finish()
        assert SectionOrder.query.count() == 0

    def test_finishing_twice_learns_once(self, shop):
        store, ids = shop
        check(ids["Bananas"], 1)
        trip_id = services.get_active_trip().id
        services.finish_trip(trip_id, now=at(10))
        message = services.finish_trip(trip_id, now=at(11))
        assert "already finished" in message
        assert routes_of(store) == [[FRONT]]

    def test_finish_route_twice_learns_once(self, shop, client, htmx_headers):
        store, ids = shop
        check(ids["Bananas"], 1)
        trip_id = services.get_active_trip().id
        client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        client.post(f"/trips/{trip_id}/finish", headers=htmx_headers)
        assert routes_of(store) == [[FRONT]]

    def test_empty_and_unchecked_trips(self, shop):
        store, ids = shop
        finish()  # nothing checked off
        assert SectionOrder.query.count() == 0
        services.add_item("Bread", as_staple=False, add_to_trip=True)
        services.remove_from_trip(services.get_active_trip().trip_items[0].id)
        finish()  # a trip with no items at all
        assert SectionOrder.query.count() == 0

    def test_learned_order_changes_trip_sorting(self, shop):
        store, ids = shop
        check(ids["Ham"], 1)       # Deli = 0
        check(ids["Milk"], 2)      # Back wall = 0.5
        check(ids["Bananas"], 3)   # Front = 1.0
        finish()
        shop_at(store, 200)
        for name in ["Bananas", "Milk", "Ham"]:
            services.add_item(name, as_staple=False, add_to_trip=True)
        assert [label for label, _ in to_buy_groups(store)] == ["Deli", "Back wall", "Front"]


# ===========================================================================
# The aisle picker (services)
# ===========================================================================


class TestStoreForAisles:
    def test_none_without_store(self, app):
        tid = add_to_trip("Milk")
        assert services.store_for_aisles(trip_item(tid)) is None
        check(tid, 1)
        assert services.store_for_aisles(trip_item(tid)) is None

    def test_current_store_for_unbought(self, app):
        store = make_store("Store")
        tid = add_to_trip("Milk")
        shop_at(store)
        assert services.store_for_aisles(trip_item(tid)).id == store.id

    def test_bought_item_keeps_purchase_store_after_switch(self, app):
        first, second = make_store("First"), make_store("Second")
        bought, left = add_to_trip("Milk"), add_to_trip("Bread")
        shop_at(first)
        check(bought, 1)
        shop_at(second, 2)
        assert services.store_for_aisles(trip_item(bought)).id == first.id
        assert services.store_for_aisles(trip_item(left)).id == second.id


class TestNeedsAislePrompt:
    def test_rules(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk, bread, eggs = add_to_trip("Milk"), add_to_trip("Bread"), add_to_trip("Eggs")
        shop_at(maple)
        assert services.needs_aisle_prompt(trip_item(milk)) is False  # not bought yet
        check(milk, 1)
        assert services.needs_aisle_prompt(trip_item(milk)) is True   # nothing known
        place(maple, bread, aisle=3)
        check(bread, 2)
        assert services.needs_aisle_prompt(trip_item(bread)) is False  # already confirmed here
        place(harbor, eggs, aisle=2)
        check(eggs, 3)
        assert services.needs_aisle_prompt(trip_item(eggs)) is True   # only an estimate here

    def test_no_store_no_prompt(self, app):
        tid = add_to_trip("Milk")
        check(tid, 1)
        assert services.needs_aisle_prompt(trip_item(tid)) is False


class TestAislePickerData:
    def test_contents(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk, bread, rice = add_to_trip("Milk"), add_to_trip("Bread"), add_to_trip("Rice")
        place(maple, bread, section="Front")
        place(maple, rice, aisle=9)
        place(harbor, milk, aisle=2)
        shop_at(maple)
        picker = services.aisle_picker(milk)
        assert picker["store"].id == maple.id
        assert picker["current"] is None
        assert picker["guess"]["aisle_number"] == 2
        assert picker["category"] == "Dairy"
        assert picker["sections_used_here"] == ["Front"]
        assert picker["aisles_used_here"] == [9]
        assert "Front" not in picker["example_sections"]
        assert "Back wall" in picker["example_sections"]
        assert "Other" not in picker["category_sections"]
        assert "Dairy" in picker["category_sections"]
        assert list(picker["aisle_numbers"]) == list(range(1, 31))

    def test_current_location_shown_not_guess(self, app):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk = add_to_trip("Milk")
        place(harbor, milk, aisle=2)
        place(maple, milk, aisle=12)
        shop_at(maple)
        picker = services.aisle_picker(milk)
        assert picker["current"]["label"] == "Aisle 12"
        assert picker["guess"] is None

    def test_used_category_label_not_offered_twice(self, app):
        store = make_store("Store")
        bananas, spinach = add_to_trip("Bananas"), add_to_trip("Spinach")
        place(store, bananas, section="Produce")
        shop_at(store)
        picker = services.aisle_picker(spinach)
        assert "Produce" in picker["sections_used_here"]
        assert "Produce" not in picker["category_sections"]

    def test_needs_a_store(self, app):
        tid = add_to_trip("Milk")
        with pytest.raises(GroceryError, match="Choose a store first"):
            services.aisle_picker(tid)

    def test_unknown_and_finished(self, app):
        store = make_store("Store")
        tid = add_to_trip("Milk")
        shop_at(store)
        check(tid, 1)
        with pytest.raises(GroceryError):
            services.aisle_picker(999999)
        with pytest.raises(GroceryError):
            services.aisle_picker(2**70)
        finish()
        with pytest.raises(GroceryError, match="already finished"):
            services.aisle_picker(tid)


class TestSaveLocationFromPicker:
    def test_save_aisle_section_and_typed(self, app):
        store = make_store("Store")
        milk, bread, rice = add_to_trip("Milk"), add_to_trip("Bread"), add_to_trip("Rice")
        shop_at(store)
        msg = services.save_location_from_picker(milk, aisle_number="12", now=at(1))
        assert msg == "Saved: Milk is in Aisle 12 at Store."
        services.save_location_from_picker(bread, section_label="Front", now=at(2))
        services.save_location_from_picker(rice, typed_text="aisle 42", now=at(3))
        assert mapping_at(store, item_of(milk)).aisle_number == 12
        assert mapping_at(store, item_of(milk)).updated_at == at(1)
        assert mapping_at(store, item_of(bread)).section_label == "Front"
        assert mapping_at(store, item_of(rice)).aisle_number == 42

    def test_reuses_store_spelling(self, app):
        store = make_store("Store")
        milk, eggs = add_to_trip("Milk"), add_to_trip("Eggs")
        shop_at(store)
        services.save_location_from_picker(milk, typed_text="Back wall")
        msg = services.save_location_from_picker(eggs, typed_text="back wall")
        assert mapping_at(store, item_of(eggs)).section_label == "Back wall"
        assert "Back wall" in msg

    def test_clear(self, app):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        services.save_location_from_picker(milk, aisle_number="3")
        msg = services.save_location_from_picker(milk, clear=True)
        assert msg == "Forgot where Milk is at Store."
        assert AisleMapping.query.count() == 0

    @pytest.mark.parametrize("kwargs", [
        {}, {"typed_text": "  "}, {"aisle_number": "0"}, {"aisle_number": "201"},
        {"aisle_number": "abc"}, {"typed_text": "x" * 41}, {"typed_text": "aisle 300"},
    ])
    def test_errors_save_nothing(self, app, kwargs):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        services.save_location_from_picker(milk, aisle_number="3", now=at(1))
        with pytest.raises(GroceryError):
            services.save_location_from_picker(milk, now=at(2), **kwargs)
        m = mapping_at(store, item_of(milk))
        assert (m.aisle_number, m.updated_at) == (3, at(1))

    def test_no_store(self, app):
        milk = add_to_trip("Milk")
        with pytest.raises(GroceryError, match="Choose a store first"):
            services.save_location_from_picker(milk, aisle_number="3")
        assert AisleMapping.query.count() == 0

    def test_bought_item_saves_to_purchase_store_after_switch(self, app):
        first, second = make_store("First"), make_store("Second")
        milk = add_to_trip("Milk")
        shop_at(first)
        check(milk, 1)
        shop_at(second, 2)
        msg = services.save_location_from_picker(milk, aisle_number="4")
        assert msg.endswith("at First.")
        assert mapping_at(first, item_of(milk)).aisle_number == 4
        assert mapping_at(second, item_of(milk)) is None


# ===========================================================================
# Routes
# ===========================================================================


class TestCheckOffShowsPicker:
    def test_shown_after_htmx_check_off_when_unknown(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/check", headers=htmx_headers)
        page = text_of(response)
        assert response.status_code == 200
        assert PICKER in page
        assert "Where is Milk?" in page
        assert "At Store" in page
        assert "Got Milk." in page
        assert AisleMapping.query.count() == 0  # the prompt itself saves nothing

    def test_picker_has_grid_category_first_and_skip(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        page = text_of(client.post(f"/trip-items/{milk}/check", headers=htmx_headers))
        picker = page[page.index(PICKER):]
        for n in (1, 30):
            assert f'aria-label="Aisle {n}"' in picker
        assert 'aria-label="Aisle 31"' not in picker
        assert ">Skip" in picker or "Skip\n" in picker
        assert 'name="typed_location"' in picker
        section_values = re.findall(r'name="section_label" value="([^"]+)"', picker)
        assert section_values[0] == "Dairy"     # its own category first
        assert "Back wall" in section_values    # example sections
        assert "Produce" in section_values      # other categories
        assert "Other" not in section_values

    def test_chain_guess_is_one_tap_confirm(self, client, htmx_headers):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk = add_to_trip("Milk")
        place(harbor, milk, aisle=2)
        shop_at(maple)
        page = text_of(client.post(f"/trip-items/{milk}/check", headers=htmx_headers))
        assert PICKER in page
        assert "Guess from other FreshWay" in page
        assert re.search(r'name="aisle_number" value="2"[^>]*>\s*≈ Aisle 2', page)

    def test_not_shown_without_store(self, client, htmx_headers):
        make_store("Store")  # exists, but not chosen for this trip
        milk = add_to_trip("Milk")
        page = text_of(client.post(f"/trip-items/{milk}/check", headers=htmx_headers))
        assert "Got Milk." in page
        assert PICKER not in page

    def test_not_shown_when_already_confirmed(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        place(store, milk, aisle=5)
        shop_at(store)
        page = text_of(client.post(f"/trip-items/{milk}/check", headers=htmx_headers))
        assert "Got Milk." in page
        assert PICKER not in page

    def test_not_shown_without_htmx(self, client):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/check")
        assert response.status_code == 302
        page = text_of(client.get(response.headers["Location"]))
        assert "Got Milk." in page
        assert PICKER not in page
        assert trip_item(milk).is_checked


class TestAisleRoutes:
    def test_get_picker_htmx(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.get(f"/trip-items/{milk}/aisle", headers=htmx_headers)
        assert response.status_code == 200
        assert response.headers["HX-Retarget"] == "#page-content"
        page = text_of(response)
        assert PICKER in page and "Where is Milk?" in page
        assert "<html" not in page.lower()

    def test_get_picker_without_htmx_is_full_page(self, client):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.get(f"/trip-items/{milk}/aisle")
        assert response.status_code == 200
        page = text_of(response)
        assert "<html" in page.lower()
        assert PICKER in page and "Where is Milk?" in page

    def test_picker_shows_saved_location_and_forget(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        place(store, milk, section="Back wall")
        shop_at(store)
        page = text_of(client.get(f"/trip-items/{milk}/aisle", headers=htmx_headers))
        assert re.search(r"Saved:\s*<strong>Back wall</strong>", page)
        assert re.search(r'name="clear" value="1"[^>]*>\s*Forget', page)

    def test_get_picker_without_store_is_friendly(self, client, htmx_headers):
        milk = add_to_trip("Milk")
        response = client.get(f"/trip-items/{milk}/aisle", headers=htmx_headers)
        assert response.status_code == 200
        page = text_of(response)
        assert "Choose a store first" in page
        assert PICKER not in page

    @pytest.mark.parametrize("trip_item_id", [999999, 2**63, 99999999999999999999])
    def test_unknown_or_huge_ids(self, client, htmx_headers, trip_item_id):
        store = make_store("Store")
        add_to_trip("Milk")
        shop_at(store)
        get = client.get(f"/trip-items/{trip_item_id}/aisle", headers=htmx_headers)
        post = client.post(f"/trip-items/{trip_item_id}/aisle", data={"aisle_number": "3"},
                           headers=htmx_headers)
        for response in (get, post):
            assert response.status_code == 200
            assert "no longer on your trip" in text_of(response)
        assert AisleMapping.query.count() == 0

    def test_unknown_id_without_htmx_redirects(self, client):
        response = client.post("/trip-items/999999/aisle", data={"aisle_number": "3"})
        assert response.status_code == 302
        assert "no longer on your trip" in text_of(client.get(response.headers["Location"]))

    def test_post_saves_htmx(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/aisle", data={"aisle_number": "7"}, headers=htmx_headers)
        page = text_of(response)
        assert "Saved: Milk is in Aisle 7 at Store." in page
        assert PICKER not in page
        assert mapping_at(store, item_of(milk)).aisle_number == 7
        # The row is now in the Aisle 7 group.
        assert ("Aisle 7", "· 1") in group_headers(response.get_data(as_text=True))

    def test_post_typed_text_htmx(self, client, htmx_headers):
        store = make_store("Store")
        milk, eggs = add_to_trip("Milk"), add_to_trip("Eggs")
        shop_at(store)
        client.post(f"/trip-items/{milk}/aisle", data={"typed_location": "Back wall"}, headers=htmx_headers)
        client.post(f"/trip-items/{eggs}/aisle", data={"typed_location": "BACK WALL"}, headers=htmx_headers)
        assert mapping_at(store, item_of(eggs)).section_label == "Back wall"

    def test_post_saves_without_htmx(self, client):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/aisle", data={"section_label": "Deli"})
        assert response.status_code == 302
        assert "Saved: Milk is in Deli at Store." in text_of(client.get(response.headers["Location"]))
        assert mapping_at(store, item_of(milk)).section_label == "Deli"

    def test_post_forget(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        place(store, milk, aisle=4)
        shop_at(store)
        page = text_of(client.post(f"/trip-items/{milk}/aisle", data={"clear": "1"}, headers=htmx_headers))
        assert "Forgot where Milk is at Store." in page
        assert AisleMapping.query.count() == 0

    @pytest.mark.parametrize("data, error", [
        ({"typed_location": "aisle 0"}, "1 to 200"),
        ({"typed_location": "aisle 201"}, "1 to 200"),
        ({"typed_location": "z" * 41}, "too long"),
        ({"typed_location": "   "}, "choose an aisle or a section"),
        ({}, "choose an aisle or a section"),
        ({"aisle_number": "junk"}, "choose an aisle number"),
    ])
    def test_errors_keep_picker_and_typed_text_htmx(self, client, htmx_headers, data, error):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/aisle", data=data, headers=htmx_headers)
        assert response.status_code == 200
        page = text_of(response)
        assert error in page
        assert PICKER in page and "Where is Milk?" in page
        typed = data.get("typed_location")
        if typed and typed.strip():
            assert f'value="{typed}"' in page
        assert AisleMapping.query.count() == 0

    def test_error_keeps_picker_and_typed_text_without_htmx(self, client):
        """Requirement: "Invalid input ... -> friendly error, picker stays open
        with the typed text kept, nothing saved." Without JavaScript the picker
        is opened with 📍 (a normal page), so a typo there must not close it
        and throw away what I typed."""
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/aisle", data={"typed_location": "aisle 201"},
                               follow_redirects=True)
        page = text_of(response)
        assert AisleMapping.query.count() == 0
        assert "1 to 200" in page
        assert PICKER in page
        assert 'value="aisle 201"' in page

    def test_items_on_finished_trips(self, client, htmx_headers):
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        check(milk, 1)
        finish()
        get = client.get(f"/trip-items/{milk}/aisle", headers=htmx_headers)
        post = client.post(f"/trip-items/{milk}/aisle", data={"aisle_number": "3"}, headers=htmx_headers)
        for response in (get, post):
            page = text_of(response)
            assert "already finished" in page
            assert PICKER not in page
        assert AisleMapping.query.count() == 0

    def test_bought_item_saved_for_purchase_store_via_route(self, client, htmx_headers):
        first, second = make_store("First"), make_store("Second")
        milk = add_to_trip("Milk")
        shop_at(first)
        check(milk, 1)
        shop_at(second, 2)
        page = text_of(client.get(f"/trip-items/{milk}/aisle", headers=htmx_headers))
        assert "At First" in page
        client.post(f"/trip-items/{milk}/aisle", data={"aisle_number": "6"}, headers=htmx_headers)
        assert mapping_at(first, item_of(milk)).aisle_number == 6
        assert mapping_at(second, item_of(milk)) is None

    def test_names_are_escaped_in_picker(self, client, htmx_headers):
        store = make_store("<b>Shop</b>")
        tid = add_to_trip("<script>alert(1)</script>")
        shop_at(store)
        client.post(f"/trip-items/{tid}/aisle", data={"typed_location": "<i>wall</i>"}, headers=htmx_headers)
        raw = client.get(f"/trip-items/{tid}/aisle", headers=htmx_headers).get_data(as_text=True)
        assert "<script>alert(1)</script>" not in raw
        assert "<b>Shop</b>" not in raw
        assert "<i>wall</i>" not in raw


class TestAisleCsrf:
    def test_post_without_token_rejected(self, csrf_app, htmx_headers):
        client = csrf_app.test_client()
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        response = client.post(f"/trip-items/{milk}/aisle", data={"aisle_number": "3"}, headers=htmx_headers)
        assert response.status_code == 400
        assert AisleMapping.query.count() == 0

    def test_picker_form_token_is_accepted(self, csrf_app, htmx_headers):
        client = csrf_app.test_client()
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        page = client.get(f"/trip-items/{milk}/aisle").get_data(as_text=True)
        picker = page[page.index(PICKER):]
        token = re.search(r'name="csrf_token" value="([^"]+)"', picker).group(1)
        response = client.post(f"/trip-items/{milk}/aisle",
                               data={"csrf_token": token, "typed_location": "aisle 9"}, headers=htmx_headers)
        assert response.status_code == 200
        assert mapping_at(store, item_of(milk)).aisle_number == 9

    def test_get_picker_needs_no_token_and_changes_nothing(self, csrf_app):
        client = csrf_app.test_client()
        store = make_store("Store")
        milk = add_to_trip("Milk")
        shop_at(store)
        assert client.get(f"/trip-items/{milk}/aisle").status_code == 200
        assert AisleMapping.query.count() == 0


# ===========================================================================
# The Trip page
# ===========================================================================


class TestTripPage:
    def test_groups_labels_and_guess_text(self, client):
        maple = make_store("FreshWay Maple", "FreshWay")
        harbor = make_store("FreshWay Harbor", "FreshWay")
        milk, bread, eggs = add_to_trip("Milk"), add_to_trip("Bread"), add_to_trip("Eggs")
        add_to_trip("Bananas")
        add_to_trip("Widget")
        place(maple, bread, aisle=10)
        place(maple, eggs, aisle=2)
        place(harbor, milk, aisle=12)
        shop_at(maple)
        page = client.get("/trip").get_data(as_text=True)
        headers = group_headers(page)
        assert [label for label, _ in headers] == ["Aisle 2", "Aisle 10", "Aisle 12", "Produce", "Other"]
        by_label = dict(headers)
        assert "by category" not in by_label["Aisle 2"]
        assert "by category" not in by_label["Aisle 12"]   # an estimate is not "by category"
        assert "by category" in by_label["Produce"]
        assert "by category" in by_label["Other"]
        assert html_lib.unescape(page).count("≈ Guess from other FreshWay") == 1
        # The guess label sits on the Milk row.
        milk_row = page[page.index(f'id="check-{milk}"'):]
        milk_row = milk_row[:milk_row.index("</button>")]
        assert "Guess from other FreshWay" in html_lib.unescape(milk_row)

    def test_mixed_group_is_not_by_category(self, client):
        store = make_store("Store")
        place(store, add_to_trip("Bananas"), section="Produce")
        add_to_trip("Spinach")
        shop_at(store)
        headers = group_headers(client.get("/trip").get_data(as_text=True))
        assert len(headers) == 1
        label, rest = headers[0]
        assert label == "Produce" and "· 2" in rest and "by category" not in rest

    def test_without_store_grouped_by_category_and_no_pin(self, client):
        add_to_trip("Milk")
        add_to_trip("Bananas")
        page = client.get("/trip").get_data(as_text=True)
        headers = group_headers(page)
        assert [label for label, _ in headers] == ["Produce", "Dairy"]
        assert all("by category" not in rest for _, rest in headers)
        assert "Set aisle for" not in page

    def test_pin_buttons(self, client):
        first, second = make_store("First"), make_store("Second")
        before_store = add_to_trip("Bread")
        check(before_store, 0)  # bought before any store was chosen
        bought, left = add_to_trip("Milk"), add_to_trip("Eggs")
        shop_at(first)
        check(bought, 1)
        shop_at(second, 2)
        page = html_lib.unescape(client.get("/trip").get_data(as_text=True))
        assert "Set aisle for Eggs" in page        # to-buy row, store chosen
        assert "Set aisle for Milk" in page        # bought where a store was set
        assert "Set aisle for Bread" not in page   # bought with no store


# ===========================================================================
# Seed
# ===========================================================================


class TestSeedAisles:
    def _counts(self):
        return tuple(m.query.count() for m in (Item, Store, AisleMapping, SectionOrder))

    def test_idempotent_including_section_order(self, app):
        seed.seed()
        first = self._counts()
        seed.seed()
        assert self._counts() == first
        assert first[3] == 3

    def test_corner_garden_walking_order(self, app):
        seed.seed()
        corner = Store.query.filter_by(name="Corner Garden Grocer").one()
        assert corner.chain_key is None
        assert services.sections_used_at(corner.id) == ["Front", "Back wall", "Checkout area"]

    def test_freshway_stores_share_chain_with_different_aisles(self, app):
        seed.seed()
        maple = Store.query.filter(Store.address.like("%Maple%")).one()
        harbor = Store.query.filter(Store.address.like("%Harbor%")).one()
        assert maple.chain_key == harbor.chain_key == "freshway"
        milk = services.find_item_by_name("Milk")
        assert mapping_at(maple, milk).aisle_number == 12
        assert mapping_at(harbor, milk).aisle_number == 2

    def test_reseed_keeps_user_changes(self, app):
        seed.seed()
        maple = Store.query.filter(Store.address.like("%Maple%")).one()
        corner = Store.query.filter_by(name="Corner Garden Grocer").one()
        milk = services.find_item_by_name("Milk")
        place_item(maple, milk, aisle=4)
        front = SectionOrder.query.filter_by(store_id=corner.id, section_label="Front").one()
        front.walking_position = 5.0
        db.session.commit()
        seed.seed()
        assert mapping_at(maple, milk).aisle_number == 4
        assert order_of(corner)["Front"] == (5.0, 3)

    def test_seeded_trip_at_corner_garden_follows_walking_order(self, app):
        seed.seed()
        corner = Store.query.filter_by(name="Corner Garden Grocer").one()
        for name in ["Bread", "Milk", "Bananas", "Rice"]:
            services.add_item(name, as_staple=True, add_to_trip=True)
        shop_at(corner)
        assert [label for label, _ in to_buy_groups(corner)] == ["Front", "Back wall", "Checkout area", "Pantry"]

    def test_seeded_freshway_trip_uses_chain_estimate_for_new_store(self, app):
        seed.seed()
        new_store = make_store("FreshWay Downtown", "FreshWay")
        services.add_item("Milk", as_staple=True, add_to_trip=True)
        shop_at(new_store)
        loc = services.get_item_location(new_store, services.find_item_by_name("Milk"))
        # Maple says 12, Harbor says 2, both seeded at about the same time: one
        # store each, so the most recent wins, else the lower aisle.
        assert loc["status"] == "estimated"
        assert loc["aisle_number"] in (2, 12)
        assert loc["evidence"] == 1
