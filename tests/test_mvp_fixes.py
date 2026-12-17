"""Regression tests for the code reviewer's findings in the MVP round.

(The unit tester's and breaker's findings already have failing tests in
tests/test_mvp_unit.py and tests/test_mvp_breaker.py.) Each test here was
written to fail BEFORE its fix.
"""

from datetime import date, datetime, time, timedelta

import receipts
import services
from models import Item, PurchaseHistory, ReceiptImport, Trip, TripItem, db, utc_now
from text_cleaning import singular

HX = {"HX-Request": "true"}


def make_item(name, staple=True):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category="Other", is_staple=staple)
    db.session.add(item)
    db.session.commit()
    return item


def buy_days_ago(item, *days_ago):
    today = utc_now().date()
    for n in days_ago:
        db.session.add(PurchaseHistory(item_id=item.id,
                                       purchased_at=datetime.combine(today - timedelta(days=n), time(12))))
    db.session.commit()


# --- Auto-add can always be switched off -------------------------------------


def test_auto_add_checkbox_shown_while_on_even_with_nothing_due(client, app):
    services.set_setting(services.AUTO_ADD_DUE, True)
    body = client.get("/pantry").get_data(as_text=True)
    assert "each new trip automatically" in body


def test_auto_add_checkbox_hidden_when_off_and_nothing_due(client, app):
    body = client.get("/pantry").get_data(as_text=True)
    assert "each new trip automatically" not in body


# --- Auto-add on every new trip, with a sensible message ---------------------


def test_carried_over_trip_also_gets_due_items(app):
    services.set_setting(services.AUTO_ADD_DUE, True)
    milk = make_item("Milk")
    buy_days_ago(milk, 21, 14, 7)
    eggs, _ = services.add_item("Eggs", as_staple=False, add_to_trip=True)
    trip = services.get_active_trip()
    # Milk was auto-added to the first trip; buy it there, leave Eggs.
    services.remove_from_trip(services.find_trip_item(trip, milk).id)
    services.finish_trip(trip.id, carry_over_unchecked=True)
    new_trip = services.get_active_trip()
    names = sorted(ti.item.display_name for ti in new_trip.trip_items)
    assert names == ["Eggs", "Milk"]


def test_running_low_on_auto_added_item_says_added(app):
    services.set_setting(services.AUTO_ADD_DUE, True)
    milk = make_item("Milk")
    buy_days_ago(milk, 21, 14, 7)
    assert services.mark_running_low(milk.id) == "Added Milk to your trip."


# --- Finish trip: Undo only offered when this tap finished it ----------------


def test_finish_undo_not_offered_when_already_finished(client, app):
    services.add_item("Eggs", as_staple=False, add_to_trip=True)
    trip_id = services.get_active_trip().id
    client.post(f"/trips/{trip_id}/finish", headers=HX)
    body = client.post(f"/trips/{trip_id}/finish", headers=HX).get_data(as_text=True)
    assert "already finished" in body
    assert f"/trips/{trip_id}/reopen" not in body


# --- Receipts: one set of word rules ------------------------------------------


def test_receipts_and_categories_share_one_singular_rule():
    assert singular("peaches") == "peach"
    assert receipts.match_score("PEACHES 3.99", "Peach") == 1.0


# --- Receipts: generic guesses don't keep brand abbreviations ----------------


def test_guess_for_unmatched_line_drops_unknown_brand_words():
    assert receipts.guessed_name("GV 2% MLK GAL") == "Milk"
    assert receipts.guessed_name("HRZN MLK") == "Milk"
    assert receipts.guessed_name("ORG GRK YOG") == "Organic greek yogurt"
    assert receipts.guessed_name("ROMA TOMATOES") == "Roma tomatoes"  # nothing abbreviated: kept


# --- Receipts: real products not thrown away, non-products not kept ----------


def test_product_words_that_look_like_receipt_words_are_kept():
    text = "SUB ROLLS 3.99\nMEMBER'S MARK WATER 4.99\nSTORE BRAND MILK 2.99\nSUBTOTAL 11.97"
    assert receipts.product_lines(text) == ["SUB ROLLS", "MEMBER'S MARK WATER", "STORE BRAND MILK"]


def test_pot_roast_is_not_potatoes():
    assert "potatoes" not in receipts.plain_words("POT ROAST")


def test_single_letter_at_end_of_name_is_kept_unless_before_price():
    assert receipts.product_lines("VITAMIN B 9.99") == ["VITAMIN B"]
    assert receipts.product_lines("BANANAS 000000004011 F 1.29 N") == ["BANANAS"]


def test_date_line_is_not_a_product():
    assert receipts.product_lines("DATE 12.16.26\nMILK 3.49") == ["MILK"]


# --- Receipts: dropped lines are reported -------------------------------------


def test_review_says_when_lines_were_left_out(app):
    text = "\n".join(f"THING{chr(65 + n % 26)}{chr(65 + n // 26)} 1.00" for n in range(85))
    review = services.review_receipt(text)
    assert len(review["rows"]) == services.MAX_RECEIPT_LINES
    assert services.receipt_lines_left_out(text) == 5


# --- Receipts: a wrong receipt can be undone ---------------------------------


def test_undo_saved_receipt_removes_its_purchases_only(app):
    milk = make_item("Milk")
    buy_days_ago(milk, 10)  # an older, real purchase
    services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True},
                           {"raw": "BREAD", "name": "Bread", "include": True}],
                          (utc_now().date() - timedelta(days=1)).isoformat())
    receipt = ReceiptImport.query.one()
    assert PurchaseHistory.query.count() == 3
    message = services.undo_receipt(receipt.id)
    assert "removed" in message.lower()
    assert PurchaseHistory.query.count() == 1
    assert ReceiptImport.query.count() == 0


def test_undo_receipt_twice_is_harmless(app):
    services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True}], utc_now().date().isoformat())
    receipt_id = ReceiptImport.query.one().id
    services.undo_receipt(receipt_id)
    services.undo_receipt(receipt_id)
    assert PurchaseHistory.query.count() == 0


def test_saving_a_receipt_offers_undo(client, app):
    form = {"purchased_on": utc_now().date().isoformat(), "store_id": "",
            "raw_0": "MILK", "name_0": "Milk", "detail_0": "", "include_0": "1"}
    body = client.post("/receipts/save", data=form, follow_redirects=True).get_data(as_text=True)
    receipt_id = ReceiptImport.query.one().id
    assert f"/receipts/{receipt_id}/undo" in body


# --- Receipt first, then a trip check-off the same day -----------------------


def test_check_off_after_same_day_receipt_records_no_second_purchase(app):
    services.save_receipt([{"raw": "MILK", "name": "Milk", "include": True}], utc_now().date().isoformat())
    services.add_item("Milk", as_staple=True, add_to_trip=True)
    trip_item = TripItem.query.one()
    services.check_off(trip_item.id)
    assert PurchaseHistory.query.count() == 1
    services.undo_check_off(trip_item.id)
    assert PurchaseHistory.query.count() == 1  # the receipt's purchase stays


# --- Database: purchases looked up by item and day use an index --------------


def test_purchase_history_has_item_and_day_index(app):
    rows = db.session.execute(db.text("PRAGMA index_list('purchase_history')")).fetchall()
    assert any(row[1] == "ix_purchase_item_day" for row in rows)


def test_existing_database_without_autoincrement_is_upgraded(app):
    """An older database (trip_item created without AUTOINCREMENT) gets the
    new table on startup, with every row and purchase link kept."""
    import models
    services.add_item("Milk", as_staple=True, add_to_trip=True)
    services.check_off(TripItem.query.one().id)
    db.session.commit()
    with db.engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
        connection.exec_driver_sql("ALTER TABLE trip_item RENAME TO trip_item_new_style")
        connection.exec_driver_sql(
            "CREATE TABLE trip_item (id INTEGER NOT NULL PRIMARY KEY, trip_id INTEGER NOT NULL "
            "REFERENCES trip(id) ON DELETE CASCADE, item_id INTEGER NOT NULL REFERENCES item(id) "
            "ON DELETE CASCADE, is_checked BOOLEAN NOT NULL, checked_at DATETIME, added_at DATETIME "
            "NOT NULL, CONSTRAINT one_row_per_item_per_trip UNIQUE (trip_id, item_id))")
        connection.exec_driver_sql("INSERT INTO trip_item SELECT * FROM trip_item_new_style")
        connection.exec_driver_sql("DROP TABLE trip_item_new_style")
        connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.commit()
    db.session.remove()
    models.upgrade_database()
    sql = db.session.execute(db.text("SELECT sql FROM sqlite_master WHERE name='trip_item'")).scalar()
    assert "AUTOINCREMENT" in sql.upper()
    assert TripItem.query.count() == 1
    assert PurchaseHistory.query.one().trip_item_id == TripItem.query.one().id


# --- Browser safety: the receipt reader can only talk to known hosts ---------


def test_connections_limited_to_this_site_and_the_cdn(client):
    policy = client.get("/").headers.get("Content-Security-Policy", "")
    assert "connect-src 'self' https://cdn.jsdelivr.net" in policy
