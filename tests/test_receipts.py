"""Receipt scanning (Stage 6): reading the text, matching, saving.

The sample receipts below are MADE UP, written in the styles real
receipts use (abbreviations, codes, prices with tax flags, totals and
payment lines). The photo-to-text step runs in the browser (Tesseract.js)
and is checked in tests/test_ui.py; these tests start from the text.
"""

from datetime import date, datetime, timedelta

import pytest

import receipts
import services
from models import Item, PurchaseHistory, ReceiptAlias, ReceiptImport, ReceiptLine, Store, TripItem, db, utc_now

HX = {"HX-Request": "true"}
TODAY = date(2026, 12, 16)

# Big-box style: item codes, tax flags, abbreviations.
SUPERCENTER = """
SAVE MONEY. LIVE BETTER.
ST# 01234 OP# 009 TE# 12 TR# 04567
GV 2% MLK GAL     007874235186 F   3.48 N
BNLS CHKN BRST    020123400000 F   9.87 N
BANANAS           000000004011 F   1.29 N
GV WHT BRD        007874201234 F   1.42 N
DAWN DISH SOAP    003700097320     3.97 X
SUBTOTAL                          20.03
TAX 1   7.000 %                    0.28
TOTAL                             20.31
VISA TEND                         20.31
VISA ************1234
CHANGE DUE                         0.00
12/15/26  18:42:07
# ITEMS SOLD 5
"""

# Supermarket style: date at the top, quantities, a coupon line.
SUPERMARKET = """
FRESH MARKET #212
2026-12-14 09:15
2 @ 0.99
LG EGGS 12CT              3.29
ORG BANANA                0.99
COFFEE GRND 12OZ          8.99
MFR COUPON               -1.00
BALANCE DUE              12.27
CASH                     20.00
CHANGE                    7.73
THANK YOU FOR SHOPPING
"""

# Warehouse club style: numbers first, long names.
WAREHOUSE = """
WAREHOUSE CLUB
  1234567 KS ORGANIC PNT BTR 2PK   11.49
  9876543 KS TOILET PAPER 30RL     23.99
  5555555 STRWB 2LB                 6.99
SUBTOTAL                           42.47
TOTAL                              42.47
12/10/2026
"""


def make(name, staple=True):
    item = Item(display_name=name, normalized_name=services.normalize_name(name),
                category=services.guess_category(name), is_staple=staple)
    db.session.add(item)
    db.session.commit()
    return item


# ---------------------------------------------------------------------------
# receipts.py: reading text
# ---------------------------------------------------------------------------


def test_supercenter_lines_and_date():
    assert receipts.product_lines(SUPERCENTER) == [
        "GV 2% MLK GAL", "BNLS CHKN BRST", "BANANAS", "GV WHT BRD", "DAWN DISH SOAP",
    ]
    assert receipts.find_date(SUPERCENTER, TODAY) == date(2026, 12, 15)


def test_supermarket_skips_coupons_totals_and_payment():
    assert receipts.product_lines(SUPERMARKET) == ["LG EGGS 12CT", "ORG BANANA", "COFFEE GRND 12OZ"]
    assert receipts.find_date(SUPERMARKET, TODAY) == date(2026, 12, 14)


def test_warehouse_drops_item_numbers():
    assert receipts.product_lines(WAREHOUSE) == [
        "KS ORGANIC PNT BTR 2PK", "KS TOILET PAPER 30RL", "STRWB 2LB",
    ]
    assert receipts.find_date(WAREHOUSE, TODAY) == date(2026, 12, 10)


@pytest.mark.parametrize("text", ["13/45/2026", "02/30/2026", "12/20/2026", "01/01/2020", "no date"])
def test_impossible_future_or_old_dates_are_ignored(text):
    assert receipts.find_date(text, TODAY) is None


def test_empty_and_junk_text():
    assert receipts.product_lines("") == []
    assert receipts.product_lines("4.99\n$$$ 1.00\n12345678 2.00") == []


@pytest.mark.parametrize("line, name, score", [
    ("GV 2% MLK GAL", "Milk", 1.0),
    ("KS ORGANIC PNT BTR 2PK", "Peanut butter", 1.0),
    ("LG EGGS 12CT", "Eggs", 1.0),
    ("ORG BANANA", "Bananas", 1.0),
    ("BNLS CHKN BRST", "Chicken breast", 1.0),
    ("BNLS CHKN BRST", "Bread", 0.0),
    ("GV WHT BRD", "Bread", 1.0),
])
def test_match_scores(line, name, score):
    assert receipts.match_score(line, name) == score


def test_best_match_prefers_more_specific_name_and_needs_enough_overlap():
    class Fake:
        def __init__(self, name, staple=True):
            self.display_name, self.is_staple = name, staple
    items = [Fake("Butter"), Fake("Peanut butter"), Fake("Bread")]
    assert receipts.best_match("PNT BTR", items).display_name == "Peanut butter"
    assert receipts.best_match("DAWN DISH SOAP", items) is None


def test_guessed_name_is_generic_and_readable():
    assert receipts.guessed_name("ORG GRK YOG 32OZ") == "Organic greek yogurt"
    assert receipts.guessed_name("STRWB 2LB") == "Strawberries"


def test_fingerprint_ignores_order_and_spacing():
    a = receipts.receipt_fingerprint(TODAY, 1, ["GV MLK", "BANANAS"])
    b = receipts.receipt_fingerprint(TODAY, 1, ["bananas", "gv   mlk"])
    assert a == b
    assert a != receipts.receipt_fingerprint(TODAY, 2, ["GV MLK", "BANANAS"])


# ---------------------------------------------------------------------------
# services: review and save
# ---------------------------------------------------------------------------


def test_review_matches_pantry_items(app):
    for name in ("Milk", "Bananas", "Bread", "Chicken breast"):
        make(name)
    review = services.review_receipt(SUPERCENTER, today=TODAY)
    assert review["purchased_on"] == date(2026, 12, 15) and review["date_found"]
    assert [(row["name"], row["matched"]) for row in review["rows"]] == [
        ("Milk", True), ("Chicken breast", True), ("Bananas", True), ("Bread", True),
        ("Dawn dish soap", False),
    ]


def test_review_without_a_date_uses_today(app):
    review = services.review_receipt("MILK 3.49", today=TODAY)
    assert review["purchased_on"] == TODAY and not review["date_found"]


def rows(*pairs):
    return [{"raw": raw, "name": name, "detail": "", "include": True} for raw, name in pairs]


def test_save_records_purchases_on_the_receipt_date(app):
    milk = make("Milk")
    message = services.save_receipt(rows(("GV 2% MLK GAL", "Milk"), ("DAWN DISH SOAP", "Dish soap")),
                                    "2026-12-15", today=TODAY)
    assert message == "Saved 2 purchases from your receipt."
    purchase = PurchaseHistory.query.filter_by(item_id=milk.id).one()
    assert purchase.purchased_at.date() == date(2026, 12, 15) and purchase.trip_item_id is None
    soap = services.find_item_by_name("Dish soap")
    assert soap is not None and soap.is_staple is False  # new things start as one-offs
    line = ReceiptLine.query.filter_by(item_id=milk.id).one()
    assert line.raw_text == "GV 2% MLK GAL" and line.purchase_id == purchase.id


def test_brand_detail_kept_but_history_stays_on_the_generic_item(app):
    milk = make("Milk")
    services.save_receipt([{"raw": "GV 2% MLK", "name": "Milk", "detail": "Great Value 2%", "include": True}],
                          "2026-12-01", today=TODAY)
    services.save_receipt([{"raw": "HORIZON ORG MLK", "name": "milk", "detail": "Horizon organic", "include": True}],
                          "2026-12-08", today=TODAY)
    assert Item.query.count() == 1
    assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 2
    assert sorted(line.detail for line in ReceiptLine.query) == ["Great Value 2%", "Horizon organic"]


def test_same_receipt_twice_is_refused(app):
    make("Milk")
    services.save_receipt(rows(("GV MLK", "Milk")), "2026-12-15", today=TODAY)
    with pytest.raises(services.GroceryError, match="already saved"):
        services.save_receipt(rows(("gv  mlk", "Milk")), "2026-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 1 and ReceiptImport.query.count() == 1


def test_purchase_already_checked_off_on_a_trip_is_not_doubled(app):
    milk = make("Milk")
    services.mark_running_low(milk.id)
    trip_item = TripItem.query.one()
    services.check_off(trip_item.id, now=datetime(2026, 12, 15, 17, 0))
    message = services.save_receipt(rows(("GV MLK", "Milk"), ("BANANAS", "Bananas")), "2026-12-15", today=TODAY)
    assert "Saved 1 purchase" in message and "1 was already recorded" in message
    assert PurchaseHistory.query.filter_by(item_id=milk.id).count() == 1
    assert ReceiptLine.query.filter_by(item_id=milk.id).one().purchase_id is None


def test_same_product_twice_on_one_receipt_counts_once(app):
    make("Bananas")
    message = services.save_receipt(rows(("BANANAS", "Bananas"), ("ORG BANANA", "Bananas")), "2026-12-15",
                                    today=TODAY)
    assert "Saved 1 purchase" in message
    assert PurchaseHistory.query.count() == 1


def test_unticked_lines_are_not_saved(app):
    data = rows(("GV MLK", "Milk"), ("BAG FEE", "Bag fee"))
    data[1]["include"] = False
    services.save_receipt(data, "2026-12-15", today=TODAY)
    assert services.find_item_by_name("Bag fee") is None


@pytest.mark.parametrize("raw_date, problem", [
    ("", "date"), ("not a date", "date"), ("2026-12-30", "future"), ("2024-01-01", "year old"),
])
def test_bad_dates_are_refused(app, raw_date, problem):
    with pytest.raises(services.GroceryError, match=problem):
        services.save_receipt(rows(("GV MLK", "Milk")), raw_date, today=TODAY)
    assert PurchaseHistory.query.count() == 0


def test_blank_name_and_nothing_ticked_are_refused(app):
    with pytest.raises(services.GroceryError):
        services.save_receipt(rows(("GV MLK", "   ")), "2026-12-15", today=TODAY)
    with pytest.raises(services.GroceryError, match="Tick at least one"):
        services.save_receipt([], "2026-12-15", today=TODAY)
    assert PurchaseHistory.query.count() == 0 and ReceiptImport.query.count() == 0


def test_corrected_match_is_remembered_for_next_time(app):
    make("Milk")
    make("Oat milk")
    review = services.review_receipt("OATLY OAT MLK 4.99", today=TODAY)
    assert review["rows"][0]["name"] == "Oat milk"
    # I bought dairy milk, actually: corrected on the review screen.
    services.save_receipt(rows(("OATLY OAT MLK", "Milk")), "2026-12-15", today=TODAY)
    assert ReceiptAlias.query.one().receipt_key == "oatly oat mlk"
    assert services.review_receipt("OATLY OAT MLK 4.99", today=TODAY)["rows"][0]["name"] == "Milk"


def test_receipt_purchases_feed_restocking(app):
    milk = make("Milk")
    for day in ("2026-11-17", "2026-11-24", "2026-12-01"):
        services.save_receipt(rows((f"MLK {day}", "Milk")), day, today=TODAY)
    suggestions = services.get_restock_suggestions(today=date(2026, 12, 9))
    assert [row["item"].id for row in suggestions] == [milk.id]
    assert suggestions[0]["usual_days"] == 7


def test_frequent_one_off_is_suggested_and_listed(app):
    yogurt = make("Greek yogurt", staple=False)
    start = date(2026, 11, 1)
    for week in range(4):
        day = start + timedelta(days=7 * week)
        services.save_receipt(rows((f"GRK YOG {week}", "Greek yogurt")), day.isoformat(), today=TODAY)
    top = services.most_bought(today=TODAY)
    assert top[0]["item"].id == yogurt.id and top[0]["days"] == 4 and top[0]["is_frequent"]
    assert [row["item"].id for row in services.get_restock_suggestions(today=TODAY)] == [yogurt.id]


def test_two_or_three_purchases_of_a_one_off_are_not_frequent(app):
    cake = make("Birthday cake", staple=False)
    for day in ("2026-10-01", "2026-11-01", "2026-12-01"):
        services.save_receipt(rows((f"CAKE {day}", "Birthday cake")), day, today=TODAY)
    assert services.get_restock_suggestions(today=TODAY) == []
    assert services.most_bought(today=TODAY)[0]["is_frequent"] is False


def test_auto_add_is_off_by_default_and_optional(app):
    milk = make("Milk")
    for days_ago in (21, 14, 7):
        db.session.add(PurchaseHistory(item_id=milk.id, purchased_at=utc_now() - timedelta(days=days_ago)))
    db.session.commit()
    eggs = make("Eggs")

    services.mark_running_low(eggs.id)  # starts a new trip
    assert [ti.item.display_name for ti in services.get_active_trip().trip_items] == ["Eggs"]
    services.finish_trip(services.get_active_trip().id, carry_over_unchecked=False)

    services.set_setting(services.AUTO_ADD_DUE, True)
    services.mark_running_low(eggs.id)
    assert sorted(ti.item.display_name for ti in services.get_active_trip().trip_items) == ["Eggs", "Milk"]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def test_receipt_page_and_review_and_save(app, client):
    make("Milk")
    store = Store(name="Corner Shop")
    db.session.add(store); db.session.commit()
    assert "Scan a receipt" in client.get("/receipts").get_data(as_text=True)

    today = utc_now().date()
    text = f"GV 2% MLK GAL 3.48\nTOTAL 3.48\n{today:%m/%d/%Y}"
    review = client.post("/receipts/review", data={"receipt_text": text}).get_data(as_text=True)
    assert "Check your receipt" in review and 'value="Milk"' in review

    response = client.post("/receipts/save", data={
        "purchased_on": today.isoformat(), "store_id": str(store.id),
        "raw_0": "GV 2% MLK GAL", "name_0": "Milk", "detail_0": "", "include_0": "1",
    })
    assert response.status_code == 302
    assert PurchaseHistory.query.one().store_id == store.id
    assert "Saved 1 purchase" in client.get("/receipts").get_data(as_text=True)


def test_review_with_no_products_keeps_the_text(app, client):
    html = client.post("/receipts/review", data={"receipt_text": "TOTAL 3.00\nhello"}).get_data(as_text=True)
    assert "No product lines found" in html and "hello" in html


def test_save_error_shows_the_review_again_with_my_corrections(app, client):
    html = client.post("/receipts/save", data={
        "purchased_on": "2099-01-01",
        "raw_0": "GV MLK", "name_0": "My corrected milk", "include_0": "1",
    }).get_data(as_text=True)
    assert "future" in html and 'value="My corrected milk"' in html
    assert PurchaseHistory.query.count() == 0


def test_receipt_text_is_escaped(app, client):
    html = client.post("/receipts/review",
                       data={"receipt_text": "<script>alert(1)</script> MILK 3.49"}).get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_make_staple_from_most_bought(app, client):
    yogurt = make("Greek yogurt", staple=False)
    client.post(f"/items/{yogurt.id}/make-staple")
    db.session.expire_all()
    assert db.session.get(Item, yogurt.id).is_staple


def test_auto_add_toggle_route(app, client):
    client.post("/settings/auto-add", data={"auto_add": "1"}, headers=HX)
    assert services.setting_is_on(services.AUTO_ADD_DUE)
    client.post("/settings/auto-add", data={}, headers=HX)
    assert not services.setting_is_on(services.AUTO_ADD_DUE)
