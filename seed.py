"""Load sample data. Safe to run many times: existing rows are reused, not duplicated.

Usage:
    python seed.py                    # sample staples and stores
    python seed.py --sample-history   # ...plus made-up past purchases, to try
                                      # "Probably running low?" (empty databases only)
"""

import sys
from datetime import timedelta

from models import AisleMapping, Item, PurchaseHistory, SectionOrder, Store, db, utc_now
from services import find_item_by_name, find_section_order, normalize_chain_name, normalize_name

SAMPLE_STAPLES = [
    ("Milk", "Dairy"),
    ("Eggs", "Dairy"),
    ("Bread", "Bakery"),
    ("Bananas", "Produce"),
    ("Spinach", "Produce"),
    ("Chicken Breast", "Meat"),
    ("Rice", "Pantry"),
    ("Coffee", "Drinks"),
    ("Paper Towels", "Household"),
    ("Toothpaste", "Personal Care"),
]

# Three fictional stores: two locations of the same chain (with different
# aisles) and one independent grocer that uses named sections instead.
SAMPLE_STORES = [
    {
        "name": "FreshWay Market",
        "chain_name": "FreshWay",
        "address": "100 Maple Ave, Springfield",
        "aisles": {"Milk": 12, "Eggs": 12, "Bread": 3, "Rice": 7, "Coffee": 8,
                   "Paper Towels": 15, "Toothpaste": 14},
    },
    {
        "name": "FreshWay Market",
        "chain_name": "FreshWay",
        "address": "45 Harbor St, Shelbyville",
        "aisles": {"Milk": 2, "Eggs": 2, "Bread": 9, "Rice": 5, "Coffee": 6,
                   "Paper Towels": 11, "Toothpaste": 10},
    },
    {
        "name": "Corner Garden Grocer",
        "chain_name": None,  # Independent store: no chain.
        "address": "7 Elm St, Springfield",
        "sections": {"Bananas": "Front", "Spinach": "Front", "Milk": "Back wall",
                     "Eggs": "Back wall", "Chicken Breast": "Back wall",
                     "Bread": "Checkout area"},
        # The order I walk it, as if already learned from a few trips.
        "walking_order": ["Front", "Back wall", "Checkout area"],
    },
]


def get_or_create_staple(name, category):
    item = find_item_by_name(name)
    if item is None:
        item = Item(display_name=name, normalized_name=normalize_name(name),
                    category=category, is_staple=True)
        db.session.add(item)
        db.session.flush()
    else:
        # It may exist as a one-off already; the sample data says it's a staple.
        item.is_staple = True
    return item


def get_or_create_store(store_data):
    # Name + address identifies a physical location, so the two FreshWay
    # stores stay separate.
    store = Store.query.filter_by(name=store_data["name"], address=store_data["address"]).first()
    if store is None:
        chain = store_data["chain_name"]
        store = Store(name=store_data["name"], chain_name=chain,
                      chain_key=normalize_chain_name(chain),
                      address=store_data["address"],
                      # Starred so the sample stores show up in the store
                      # picker. Only set when created: if I un-star one,
                      # seeding again won't star it back.
                      is_favorite=True)
        db.session.add(store)
        db.session.flush()
    return store


def set_mapping_if_missing(store, item, aisle_number=None, section_label=None):
    exists = AisleMapping.query.filter_by(store_id=store.id, item_id=item.id).first()
    if exists is None:
        db.session.add(AisleMapping(store_id=store.id, item_id=item.id,
                                    aisle_number=aisle_number, section_label=section_label))


def set_walking_order_if_missing(store, section_label, position):
    # Ignoring case, so a learned "front" isn't joined by a second "Front".
    if find_section_order(store.id, section_label) is None:
        # Steps of 0.5, the same scale learning uses (see learn_walking_order).
        db.session.add(SectionOrder(store_id=store.id, section_label=section_label,
                                    walking_position=position * 0.5, observations=3))


def seed():
    items_by_name = {name: get_or_create_staple(name, category)
                     for name, category in SAMPLE_STAPLES}

    for store_data in SAMPLE_STORES:
        store = get_or_create_store(store_data)
        for name, aisle in store_data.get("aisles", {}).items():
            set_mapping_if_missing(store, items_by_name[name], aisle_number=aisle)
        for name, section in store_data.get("sections", {}).items():
            set_mapping_if_missing(store, items_by_name[name], section_label=section)
        for position, section in enumerate(store_data.get("walking_order", [])):
            set_walking_order_if_missing(store, section, position)

    db.session.commit()


# Sample purchases for trying "Probably running low?" without waiting weeks:
# (staple, days between purchases, days since the last one).
SAMPLE_HISTORY = [
    ("Milk", 7, 9),      # weekly, 9 days ago -> suggested
    ("Coffee", 14, 20),  # every 2 weeks, 20 days ago -> suggested
    ("Eggs", 10, 4),     # every 10 days, 4 days ago -> not yet
]


def seed_sample_history(today=None):
    """Add three past purchases each for a few sample staples.

    Only runs on a database with NO purchase history at all, so it can never
    mix made-up purchases into real ones (and running it twice adds nothing).
    Returns how many purchase records it added.
    """
    if PurchaseHistory.query.first() is not None:
        return 0
    # A date AND time (a datetime), despite the name: purchases need both.
    today = today or utc_now()
    added = 0
    for name, every_days, days_ago in SAMPLE_HISTORY:
        item = find_item_by_name(name)
        if item is None or not item.is_staple:
            continue
        for times_back in range(3):
            purchased_at = today - timedelta(days=days_ago + times_back * every_days)
            db.session.add(PurchaseHistory(item_id=item.id, purchased_at=purchased_at))
            added += 1
    db.session.commit()
    return added


if __name__ == "__main__":
    from app import create_app

    with create_app().app_context():
        items_before, stores_before = Item.query.count(), Store.query.count()
        seed()
        items_added = Item.query.count() - items_before
        stores_added = Store.query.count() - stores_before
        if items_added or stores_added:
            print(f"Added {items_added} sample items and {stores_added} sample stores.")
        else:
            print("Already seeded: nothing new to add. (Running this again is always safe.)")
        # Opt-in, because these purchases aren't real.
        if "--sample-history" in sys.argv:
            added = seed_sample_history()
            if added:
                print(f"Added {added} sample purchases (Milk and Coffee will show as running low).")
            else:
                print("Skipped sample purchases: this database already has purchase history.")
