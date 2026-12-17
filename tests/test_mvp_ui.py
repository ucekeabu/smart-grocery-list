"""Independent MVP UI tests (Playwright, 390x844, spot checks at 320x568).

Each test runs the real app (CSRF on) on its own temporary SQLite file,
like conftest's `live_server`, but this fixture also hands back the Flask
app so a test can create purchase history / past trips through services.
Screenshots go to screenshots/mvp-*.png.
"""

import os
import re
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

import services
from app import create_app
from models import AisleMapping, Item, PurchaseHistory, ReceiptLine, Trip, db

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(PROJECT_ROOT, "screenshots")
MIN_TAP = 44


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def live(tmp_path):
    flask_app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-key",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'mvp.db'}",
        "WTF_CSRF_ENABLED": True,
    })
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", app=flask_app)
    finally:
        server.shutdown()
        with flask_app.app_context():
            db.engine.dispose()


def _new_page(browser, live, width, height):
    context = browser.new_context(
        viewport={"width": width, "height": height}, is_mobile=True, has_touch=True,
        device_scale_factor=2, base_url=live.url,
    )
    pg = context.new_page()
    pg.set_default_timeout(10_000)
    return context, pg


@pytest.fixture
def page(browser, live):
    context, pg = _new_page(browser, live, 390, 844)
    yield pg
    context.close()


@pytest.fixture
def small_page(browser, live):
    context, pg = _new_page(browser, live, 320, 568)
    yield pg
    context.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def shot(page, name, full_page=False):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"mvp-{name}.png"), full_page=full_page)


def today():
    return services.utc_now().date()


def swap(page, locator):
    """Tap something that makes HTMX replace #page-content; wait for it."""
    old = page.locator("#page-content").element_handle()
    locator.click()
    page.wait_for_function("el => !el.isConnected", arg=old)
    settle(page)


def settle(page):
    """Wait until HTMX has finished settling the new content."""
    page.wait_for_function(
        "() => !document.querySelector('.htmx-settling, .htmx-swapping, .htmx-added, .htmx-request')")


def add_from_bar(page, name, kind="staple", also_trip=False):
    page.get_by_label("Item name").fill(name)
    page.locator("#add-form label", has_text="Just this once" if kind == "once" else "Staple").click()
    if also_trip:
        page.get_by_label("Add to trip too").check()
    swap(page, page.get_by_role("button", name="Add", exact=True))
    # The add box's 150ms-delayed suggestion lookup still fires after Add;
    # while it runs, taps on the list are blocked by design. Let it finish.
    page.wait_for_timeout(300)
    settle(page)


def toast(page):
    return page.locator("#page-content .toast")


def pantry_row(page, name):
    return page.locator("#page-content li").filter(
        has=page.locator("p.font-medium", has_text=re.compile(rf"^{re.escape(name)}$")))


def group_headers(page):
    return [t.split("·")[0].strip()
            for t in page.locator("#page-content h2.sticky").all_text_contents()]


def choose_store_by_typing(page, name):
    page.goto("/stores")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    form.get_by_label("Store name").fill(name)
    with page.expect_navigation(url=re.compile(r"/trip$")):
        form.get_by_role("button", name="Add and shop here").click()
    expect(page.get_by_text("Shopping at")).to_be_visible()


def seed_receipt(live, names, days_ago, store_id=None):
    """Record purchases through services.save_receipt, dated `days_ago`."""
    with live.app.app_context():
        rows = [{"raw": n.upper(), "name": n, "include": True} for n in names]
        services.save_receipt(rows, (today() - timedelta(days=days_ago)).isoformat(), store_id)


TAP_JS = """
(root) => {
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary';
  const scope = root ? document.querySelector(root) : document;
  const out = [];
  for (const el of scope.querySelectorAll(sel)) {
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    if (el.closest('[hidden]')) continue;
    let target = el;
    if ((el.type === 'radio' || el.type === 'checkbox') && el.closest('label')) target = el.closest('label');
    if (el.type === 'file' && el.closest('label')) target = el.closest('label');
    const r = target.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (el.closest('details:not([open])') && el.tagName !== 'SUMMARY') continue;
    const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder ||
                  el.name || el.tagName).trim().replace(/\\s+/g, ' ');
    out.push({tag: el.tagName.toLowerCase(), name: name.slice(0, 40),
              w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10});
  }
  return out;
}
"""


def small_targets(page, root=None):
    return [t for t in page.evaluate(TAP_JS, root) if t["w"] < MIN_TAP or t["h"] < MIN_TAP]


OVERFLOW_JS = """
(vw) => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0) continue;
    const st = getComputedStyle(el);
    if (r.right > vw + 1 || r.left < -1) {
      out.push({tag: el.tagName.toLowerCase(), cls: (el.className || '').toString().slice(0, 40),
                text: (el.innerText || '').slice(0, 30), left: Math.round(r.left), right: Math.round(r.right)});
    }
  }
  return {sw: document.documentElement.scrollWidth, iw: window.innerWidth, offenders: out.slice(0, 5)};
}
"""


def assert_no_overflow(page, width, where):
    m = page.evaluate(OVERFLOW_JS, width)
    ok = m["sw"] <= width and m["iw"] <= width and not m["offenders"]
    if not ok:
        shot(page, f"overflow-{re.sub(r'[^a-z0-9]+', '-', where.lower())}", full_page=True)
    assert ok, f"{where}: horizontal overflow {m}"


def bottom_stack_top(page):
    """Top edge (px) of whatever is fixed to the bottom: aisle sheet or bar."""
    return page.evaluate("""() => {
        let top = window.innerHeight;
        for (const el of document.querySelectorAll('body *')) {
            const st = getComputedStyle(el);
            if (st.position !== 'fixed' || st.display === 'none') continue;
            if (el.id === 'loading-bar' || el.classList.contains('toast')) continue;
            const r = el.getBoundingClientRect();
            if (r.height > 0 && r.bottom >= window.innerHeight - 2) top = Math.min(top, r.top);
        }
        return top;
    }""")


# ---------------------------------------------------------------------------
# 1. Full workflow
# ---------------------------------------------------------------------------


def test_full_workflow_add_trip_store_aisle_finish_undo(page, live):
    page.goto("/pantry")
    # "Add to trip too" is there and OFF by default.
    expect(page.get_by_label("Add to trip too")).not_to_be_checked()
    shot(page, "pantry-add-bar")
    add_from_bar(page, "Milk", also_trip=True)
    expect(toast(page)).to_contain_text("Added Milk to your pantry.")
    expect(toast(page)).to_contain_text("Added Milk to your trip.")
    expect(pantry_row(page, "Milk")).to_contain_text("On trip")
    add_from_bar(page, "Bread", also_trip=True)
    expect(pantry_row(page, "Bread")).to_contain_text("On trip")

    page.get_by_role("link", name="Trip").click()
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Bread")).to_be_visible()

    # Choose a store (Trip -> Start trip -> type one in).
    page.get_by_role("button", name="Start trip: choose store").click()
    expect(page).to_have_url(re.compile(r"/stores"))
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    form.get_by_label("Store name").fill("Corner Market")
    with page.expect_navigation(url=re.compile(r"/trip$")):
        form.get_by_role("button", name="Add and shop here").click()
    expect(page.get_by_role("link", name=re.compile("Shopping at Corner Market"))).to_be_visible()

    # Check off Milk: compact aisle panel appears; pick a section.
    swap(page, page.get_by_role("button", name="Check off Milk"))
    sheet = page.locator("#aisle-picker")
    expect(sheet).to_be_visible()
    expect(sheet.get_by_role("heading", name="Where is Milk?")).to_be_visible()
    shot(page, "aisle-panel")
    box = sheet.bounding_box()
    # "Compact": the panel should leave most of the screen for the list.
    assert box["height"] <= 844 * 0.6, f"aisle panel is {box['height']}px tall"
    swap(page, sheet.get_by_role("button", name="Dairy", exact=True))
    expect(page.locator("#aisle-picker")).to_have_count(0)
    expect(toast(page)).to_contain_text("Saved: Milk is in Dairy at Corner Market.")

    # Check off Bread: Skip closes the panel and saves nothing.
    swap(page, page.get_by_role("button", name="Check off Bread"))
    expect(page.locator("#aisle-picker")).to_be_visible()
    swap(page, page.locator("#aisle-picker").get_by_role("link", name="Skip"))
    expect(page.locator("#aisle-picker")).to_have_count(0)
    with live.app.app_context():
        bread = services.find_item_by_name("Bread")
        assert AisleMapping.query.filter_by(item_id=bread.id).count() == 0
        milk = services.find_item_by_name("Milk")
        assert AisleMapping.query.filter_by(item_id=milk.id).one().section_label == "Dairy"

    # Everything checked: Finish trip is right there.
    expect(page.get_by_text("Everything's in the cart")).to_be_visible()
    finish = page.get_by_role("button", name="Finish trip")
    expect(finish).to_be_in_viewport()
    shot(page, "all-checked")
    swap(page, finish)
    expect(toast(page)).to_contain_text("Trip finished. You bought 2 items.")
    undo = page.locator("#undo-last-action")
    expect(undo).to_be_visible()
    shot(page, "finish-undo-toast")

    # Undo the finish.
    swap(page, undo)
    expect(toast(page)).to_contain_text("Trip reopened.")
    expect(page.locator("#page-content li", has_text="Milk")).to_contain_text("Bought")
    expect(page.get_by_role("link", name=re.compile("Shopping at Corner Market"))).to_be_visible()

    # Finish again.
    swap(page, page.get_by_role("button", name="Finish trip"))
    expect(toast(page)).to_contain_text("Trip finished.")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()

    # Pantry shows both available again.
    page.get_by_role("link", name="Pantry", exact=True).click()
    for name in ("Milk", "Bread"):
        expect(pantry_row(page, name).get_by_role("button", name=f"Running low on {name}")).to_be_visible()
    with live.app.app_context():
        purchases = PurchaseHistory.query.all()
        assert sorted(p.item.display_name for p in purchases) == ["Bread", "Milk"]
        assert all(p.store_id is not None for p in purchases)
        assert Trip.query.filter_by(status="completed").count() == 1
        assert Trip.query.filter_by(status="active").count() == 0


# ---------------------------------------------------------------------------
# 2. Undo after removing
# ---------------------------------------------------------------------------


def test_undo_remove_trip_item(page, live):
    page.goto("/trip")
    add_from_bar(page, "Candles", kind="once")
    add_from_bar(page, "Rice", kind="staple")
    swap(page, page.get_by_role("button", name="Remove Candles from trip"))
    expect(toast(page)).to_contain_text("Removed Candles from this trip.")
    expect(page.get_by_role("button", name="Check off Candles")).to_have_count(0)
    shot(page, "trip-remove-undo")
    undo = page.locator("#undo-last-action")
    # The Undo toast must not cover the remaining list rows / add bar.
    ub = page.locator(".toast-with-undo").bounding_box()
    assert ub["y"] + ub["height"] <= bottom_stack_top(page) + 1
    swap(page, undo)
    expect(page.get_by_role("button", name="Check off Candles")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Rice")).to_be_visible()


def test_undo_remove_pantry_staple(page, live):
    page.goto("/pantry")
    add_from_bar(page, "Olive Oil")
    add_from_bar(page, "Flour")
    pantry_row(page, "Olive Oil").get_by_label("Edit Olive Oil").click()
    swap(page, pantry_row(page, "Olive Oil").get_by_role("button", name="Remove from pantry"))
    expect(toast(page)).to_contain_text("Removed Olive Oil from your pantry.")
    expect(pantry_row(page, "Olive Oil")).to_have_count(0)
    shot(page, "pantry-remove-undo")
    swap(page, page.locator("#undo-last-action"))
    expect(pantry_row(page, "Olive Oil")).to_have_count(1)
    expect(pantry_row(page, "Flour")).to_have_count(1)


# ---------------------------------------------------------------------------
# 3. "Done shopping?" and Finish placement
# ---------------------------------------------------------------------------


def test_done_shopping_link_and_finish_placement(page, live):
    page.goto("/trip")
    names = [f"Thing {n}" for n in range(1, 13)]
    for name in names:
        add_from_bar(page, name, kind="once")
    # Nothing bought yet: no "Done shopping?" link.
    expect(page.get_by_role("link", name="Done shopping?")).to_have_count(0)
    swap(page, page.get_by_role("button", name="Check off Thing 1", exact=True))
    link = page.get_by_role("link", name="Done shopping?")
    expect(link).to_be_visible()
    shot(page, "done-shopping-link")
    page.wait_for_timeout(4500)  # let the success toast fade
    link.click()
    page.wait_for_timeout(500)
    finish = page.get_by_role("button", name="Finish trip")
    expect(finish).to_be_in_viewport()
    fb = finish.bounding_box()
    assert fb["y"] + fb["height"] <= bottom_stack_top(page) + 1, "Finish trip hidden behind the bottom bar"
    shot(page, "done-shopping-jump")

    # Check everything off: link goes away, Finish sits at the top.
    for name in names[1:]:
        swap(page, page.get_by_role("button", name=f"Check off {name}", exact=True))
    expect(page.get_by_role("link", name="Done shopping?")).to_have_count(0)
    page.evaluate("window.scrollTo(0, 0)")
    finish = page.get_by_role("button", name="Finish trip")
    expect(finish).to_be_in_viewport()
    # It comes before the "In the cart" list.
    order = page.evaluate("""() => {
        const f = document.querySelector('#finish-trip');
        const cart = [...document.querySelectorAll('#page-content h2')].find(h => h.textContent.includes('In the cart'));
        return f.compareDocumentPosition(cart) & Node.DOCUMENT_POSITION_FOLLOWING;
    }""")
    assert order, "Finish trip should come before the In the cart list"
    # Only one Finish trip button on the page.
    expect(page.get_by_role("button", name="Finish trip")).to_have_count(1)


# ---------------------------------------------------------------------------
# 4. "Probably running low?"
# ---------------------------------------------------------------------------


def _seed_rhythms(live):
    with live.app.app_context():
        for name in ("Milk", "Eggs", "Coffee"):
            services.add_item(name, True, False)
    # Every 7 days, last one 8 days ago -> due.
    for days_ago in (22, 15, 8):
        seed_receipt(live, ["Milk", "Eggs", "Coffee"], days_ago)


def test_running_low_not_yet_and_add_to_trip(page, live):
    _seed_rhythms(live)
    page.goto("/pantry")
    box = page.locator("section[aria-labelledby=restock-title]")
    expect(box).to_be_visible()
    expect(box).to_contain_text("Probably running low?")
    for name in ("Milk", "Eggs", "Coffee"):
        expect(box).to_contain_text(name)
    auto = box.get_by_label("Add these to each new trip automatically")
    expect(auto).not_to_be_checked()
    shot(page, "restock-box")

    swap(page, box.get_by_role("button", name="Not yet: Milk"))
    expect(toast(page)).to_contain_text("again in")
    box = page.locator("section[aria-labelledby=restock-title]")
    expect(box).not_to_contain_text("Milk")
    # Milk is still in the pantry itself.
    expect(pantry_row(page, "Milk")).to_have_count(1)

    swap(page, box.get_by_role("button", name="Add Eggs to trip"))
    expect(toast(page)).to_contain_text("Added Eggs to your trip.")
    box = page.locator("section[aria-labelledby=restock-title]")
    expect(box).not_to_contain_text("Eggs")
    expect(pantry_row(page, "Eggs")).to_contain_text("On trip")

    # Auto-add is off: the new trip has Eggs only, not Coffee.
    page.goto("/trip")
    expect(page.get_by_role("button", name="Check off Eggs")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Coffee")).to_have_count(0)

    # Milk stays hidden after a reload.
    page.goto("/pantry")
    expect(page.locator("section[aria-labelledby=restock-title]")).not_to_contain_text("Milk")


def test_running_low_auto_add_when_ticked(page, live):
    _seed_rhythms(live)
    page.goto("/pantry")
    box = page.locator("section[aria-labelledby=restock-title]")
    auto = box.get_by_label("Add these to each new trip automatically")
    old = page.locator("#page-content").element_handle()
    auto.check()
    page.wait_for_function("el => !el.isConnected", arg=old)
    expect(toast(page)).to_contain_text("New trips will start with what's probably running low.")
    expect(page.get_by_label("Add these to each new trip automatically")).to_be_checked()
    shot(page, "restock-auto-on")

    # Starting a new trip (adding a one-off) brings the due staples along.
    page.goto("/trip")
    add_from_bar(page, "Candles", kind="once")
    for name in ("Candles", "Milk", "Eggs", "Coffee"):
        expect(page.get_by_role("button", name=f"Check off {name}", exact=True)).to_be_visible()

    # And it can be turned off again.
    page.goto("/pantry")
    # Everything is on the trip now, so the box (and its checkbox) is gone.
    expect(page.locator("section[aria-labelledby=restock-title]")).to_have_count(0)


# ---------------------------------------------------------------------------
# 5. Receipts
# ---------------------------------------------------------------------------


def _receipt_text(days_ago=2):
    d = today() - timedelta(days=days_ago)
    return (
        "FRESHWAY MARKET\n"
        f"{d.month:02d}/{d.day:02d}/{d.year}\n"
        "GV 2% MLK GAL        3.49\n"
        "BNNA                 1.29\n"
        "SPKL WTR 12PK        5.99\n"
        "SUBTOTAL            10.77\n"
        "TAX                  0.00\n"
        "TOTAL               10.77\n"
        "VISA                10.77\n"
    )


def _review(page, text):
    page.goto("/receipts")
    page.get_by_label("Receipt text (you can also type or paste it)").fill(text)
    with page.expect_navigation():
        page.get_by_role("button", name="Review").click()
    expect(page.get_by_role("heading", name="Check your receipt")).to_be_visible()


def test_receipt_paste_review_correct_save_and_duplicate(page, live):
    with live.app.app_context():
        services.add_item("Milk", True, False)
    _review(page, _receipt_text())
    rows = page.locator("form li")
    expect(rows).to_have_count(3)
    # Milk was matched to the pantry item; the date was found.
    expect(page.get_by_label("Product for GV 2% MLK GAL")).to_have_value("Milk")
    expect(page.get_by_text("No date found")).to_have_count(0)
    expect(page.locator("input[name=purchased_on]")).to_have_value((today() - timedelta(days=2)).isoformat())
    shot(page, "receipt-review", full_page=True)
    assert_no_overflow(page, 390, "receipt review")
    bad = small_targets(page, "#page-content")
    assert not bad, f"receipt review small tap targets: {bad}"

    # Correct a name and add a brand.
    water = page.get_by_label("Product for SPKL WTR 12PK")
    water.fill("Sparkling water")
    page.get_by_label("Brand or size for SPKL WTR 12PK (optional)").fill("La Croix 12 pack")
    expect(page.get_by_label("Product for BNNA")).not_to_have_value("")
    banana_name = page.get_by_label("Product for BNNA").input_value()
    with page.expect_navigation():
        page.get_by_role("button", name="Save purchases").click()
    expect(page.locator("#page-content .toast")).to_contain_text("Saved 3 purchases from your receipt.")
    with live.app.app_context():
        names = sorted(p.item.display_name for p in PurchaseHistory.query.all())
        assert names == sorted(["Milk", banana_name, "Sparkling water"])
        line = ReceiptLine.query.filter_by(raw_text="SPKL WTR 12PK").one()
        assert line.item.display_name == "Sparkling water"
        assert line.detail == "La Croix 12 pack"
        # Generic name kept for the item; brand kept separately.
        assert services.find_item_by_name("Sparkling water") is not None
        assert services.find_item_by_name("La Croix 12 pack") is None

    # Same receipt again: refused, nothing added.
    _review(page, _receipt_text())
    # The correction was remembered.
    expect(page.get_by_label("Product for SPKL WTR 12PK")).to_have_value("Sparkling water")
    page.get_by_role("button", name="Save purchases").click()
    page.wait_for_load_state()
    expect(page.locator("#page-content [role=alert]")).to_contain_text("already saved")
    shot(page, "receipt-duplicate")
    with live.app.app_context():
        assert PurchaseHistory.query.count() == 3


def test_receipt_most_bought_and_plus_pantry(page, live):
    # Bananas bought on 4 different days (never a staple); Milk (a staple) on 2.
    with live.app.app_context():
        services.add_item("Milk", True, False)
    for days_ago in (30, 20, 10, 3):
        seed_receipt(live, ["Bananas"], days_ago)
    for days_ago in (12, 5):
        seed_receipt(live, ["Milk"], days_ago)
    page.goto("/receipts")
    expect(page.get_by_role("heading", name="Your most bought")).to_be_visible()
    rows = page.locator("ul li")
    expect(rows.nth(0)).to_contain_text("Bananas")
    expect(rows.nth(0)).to_contain_text("4 days")
    expect(rows.nth(1)).to_contain_text("Milk")
    # Milk is already a staple: no "+ Pantry".
    expect(rows.nth(1).get_by_role("button")).to_have_count(0)
    shot(page, "receipts-most-bought", full_page=True)
    assert_no_overflow(page, 390, "receipts page")
    bad = small_targets(page, "#page-content")
    assert not bad, f"receipts page small tap targets: {bad}"

    with page.expect_navigation():
        page.get_by_role("button", name="Add Bananas to pantry").click()
    expect(page.locator("#page-content .toast")).to_contain_text("Bananas is now in your pantry.")
    expect(page.get_by_role("button", name="Add Bananas to pantry")).to_have_count(0)
    page.goto("/pantry")
    expect(pantry_row(page, "Bananas")).to_have_count(1)


def test_frequent_receipt_item_is_suggested_for_restock(page, live):
    # A non-staple bought on 4 days every ~7 days, last 9 days ago, should be suggested.
    for days_ago in (30, 23, 16, 9):
        seed_receipt(live, ["Bananas"], days_ago)
    page.goto("/pantry")
    box = page.locator("section[aria-labelledby=restock-title]")
    expect(box).to_contain_text("Bananas")


# ---------------------------------------------------------------------------
# 6. Walking order learned from earlier trips
# ---------------------------------------------------------------------------


def test_trip_groups_follow_learned_walking_order(page, live):
    places = {"Bread": "Back wall", "Salami": "Deli", "Flowers": "Front"}
    walk = ["Flowers", "Salami", "Bread"]  # Front -> Deli -> Back wall
    with live.app.app_context():
        store = services.add_manual_store("Learning Mart")
        store_id = store.id
        now = services.utc_now() - timedelta(days=10)
        for trip_number in range(2):
            for name in walk:
                if trip_number == 0:
                    services.add_item(name, True, True)
                else:
                    services.mark_running_low(services.find_item_by_name(name).id)
            services.choose_store_for_trip(store_id, now=now)
            trip = services.get_active_trip()
            for name in walk:
                item = services.find_item_by_name(name)
                services.set_item_location(store_id, item.id, section_label=places[name])
                ti = next(t for t in trip.trip_items if t.item_id == item.id)
                now += timedelta(minutes=3)
                services.check_off(ti.id, now=now)
            services.finish_trip(trip.id, now=now + timedelta(minutes=1))
            now += timedelta(days=3)
        # A third trip, not yet shopped.
        for name in walk:
            services.mark_running_low(services.find_item_by_name(name).id)
        services.choose_store_for_trip(store_id)

    page.goto("/trip")
    expect(page.get_by_text("Learning Mart")).to_be_visible()
    headers = group_headers(page)
    shot(page, "walking-order", full_page=True)
    # Alphabetical/default would be Back wall, Deli, Front.
    assert headers == ["Front", "Deli", "Back wall"], headers


def test_incomplete_trip_does_not_reset_learned_order(page, live):
    places = {"Bread": "Back wall", "Salami": "Deli", "Flowers": "Front"}
    walk = ["Flowers", "Salami", "Bread"]
    with live.app.app_context():
        store_id = services.add_manual_store("Learning Mart").id
        now = services.utc_now() - timedelta(days=10)
        for trip_number in range(3):
            for name in walk:
                if trip_number == 0:
                    services.add_item(name, True, True)
                else:
                    services.mark_running_low(services.find_item_by_name(name).id)
            services.choose_store_for_trip(store_id, now=now)
            trip = services.get_active_trip()
            for name in walk:
                item = services.find_item_by_name(name)
                services.set_item_location(store_id, item.id, section_label=places[name])
                ti = next(t for t in trip.trip_items if t.item_id == item.id)
                now += timedelta(minutes=3)
                services.check_off(ti.id, now=now)
            services.finish_trip(trip.id, now=now + timedelta(minutes=1))
            now += timedelta(days=3)
        # One short, unusual trip: only Bread then Flowers (Back wall before Front).
        for name in ("Bread", "Flowers"):
            services.mark_running_low(services.find_item_by_name(name).id)
        services.choose_store_for_trip(store_id, now=now)
        trip = services.get_active_trip()
        for name in ("Bread", "Flowers"):
            item = services.find_item_by_name(name)
            ti = next(t for t in trip.trip_items if t.item_id == item.id)
            now += timedelta(minutes=3)
            services.check_off(ti.id, now=now)
        services.finish_trip(trip.id, now=now + timedelta(minutes=1))
        for name in walk:
            services.mark_running_low(services.find_item_by_name(name).id)
        services.choose_store_for_trip(store_id)

    page.goto("/trip")
    headers = group_headers(page)
    # Deli is never moved by the short trip; three normal trips outweigh one odd one.
    assert headers == ["Front", "Deli", "Back wall"], headers


# ---------------------------------------------------------------------------
# 7. Accessibility and layout
# ---------------------------------------------------------------------------


def _trip_at_store_with_items(page, live, names, store="Corner Market"):
    with live.app.app_context():
        for name in names:
            services.add_item(name, True, True)
    choose_store_by_typing(page, store)


def test_escape_closes_aisle_panel(page, live):
    _trip_at_store_with_items(page, live, ["Milk", "Eggs"])
    swap(page, page.get_by_role("button", name="Check off Milk"))
    expect(page.locator("#aisle-picker")).to_be_visible()
    # Focus moved into the panel (its title), so screen readers announce it.
    focused = page.evaluate("document.activeElement && document.activeElement.id")
    assert focused == "aisle-picker-title", focused
    page.evaluate("window.__noReload = 1")
    old = page.locator("#page-content").element_handle()
    page.keyboard.press("Escape")
    page.wait_for_function("el => !el.isConnected", arg=old)
    settle(page)
    assert page.evaluate("window.__noReload") == 1, "Escape reloaded the whole page"
    expect(page.locator("#aisle-picker")).to_have_count(0)
    # Focus is somewhere sensible, not lost on <body>.
    tag = page.evaluate("document.activeElement.tagName")
    assert tag != "BODY", "focus lost after Escape"

    # Escape typed in the panel's text box also closes it.
    swap(page, page.get_by_role("button", name="Check off Eggs"))
    page.get_by_label("Another aisle or section").fill("Aisle 9")
    page.evaluate("window.__noReload = 1")
    old = page.locator("#page-content").element_handle()
    page.keyboard.press("Escape")
    page.wait_for_function("el => !el.isConnected", arg=old)
    settle(page)
    assert page.evaluate("window.__noReload") == 1, "Escape reloaded the whole page"
    expect(page.locator("#aisle-picker")).to_have_count(0)


def test_aisle_panel_typed_location_and_tap_targets(page, live):
    _trip_at_store_with_items(page, live, ["Milk", "Eggs", "Rice", "Beans"])
    swap(page, page.get_by_role("button", name="Check off Rice"))
    bad = small_targets(page, "#aisle-picker")
    assert not bad, f"aisle panel small tap targets: {bad}"
    assert_no_overflow(page, 390, "aisle panel")
    # The list above stays usable: the next item can still be seen.
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    mb = page.get_by_role("button", name="Check off Milk").bounding_box()
    assert mb["y"] + mb["height"] <= page.locator("#aisle-picker").bounding_box()["y"], \
        "first unchecked row is hidden behind the aisle panel"
    page.get_by_label("Another aisle or section").fill("Aisle 7")
    swap(page, page.locator("#aisle-picker").get_by_role("button", name="Save", exact=True))
    expect(toast(page)).to_contain_text("Saved: Rice is in Aisle 7")


def test_focus_not_hidden_behind_fixed_bars(page, live):
    names = [f"Item {n:02d}" for n in range(1, 16)]
    with live.app.app_context():
        for name in names:
            services.add_item(name, True, True)
    for path in ("/trip", "/pantry"):
        page.goto(path)
        page.locator("body").click(position={"x": 5, "y": 5})
        hidden = []
        for _ in range(60):
            page.keyboard.press("Tab")
            info = page.evaluate("""() => {
                const el = document.activeElement;
                if (!el || el === document.body) return null;
                const fixedParent = el.closest('.fixed, .aisle-sheet, .toast');
                const r = el.getBoundingClientRect();
                return {inFixed: !!fixedParent, top: r.top, bottom: r.bottom,
                        name: (el.getAttribute('aria-label') || el.innerText || el.name || '').slice(0, 30)};
            }""")
            if info is None or info["inFixed"]:
                continue
            limit = bottom_stack_top(page)
            # Sticky group headers are about 2rem tall at the top.
            if info["bottom"] > limit + 1 or info["top"] < 0:
                hidden.append((path, info["name"], round(info["top"]), round(info["bottom"]), limit))
        assert not hidden, f"focused elements hidden behind fixed bars: {hidden[:5]}"


def test_focus_not_hidden_behind_sticky_group_header(page, live):
    names = [f"Item {n:02d}" for n in range(1, 16)]
    with live.app.app_context():
        for name in names:
            services.add_item(name, True, True)
    page.goto("/trip")
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    # Shift+Tab back up through the list from the bottom.
    page.get_by_label("Item name").focus()
    covered = []
    for _ in range(40):
        page.keyboard.press("Shift+Tab")
        info = page.evaluate("""() => {
            const el = document.activeElement;
            if (!el || el === document.body || el.closest('.fixed')) return null;
            const r = el.getBoundingClientRect();
            let headerBottom = 0;
            for (const h of document.querySelectorAll('#page-content h2.sticky')) {
                const hr = h.getBoundingClientRect();
                if (hr.top <= 1 && hr.bottom > 0) headerBottom = Math.max(headerBottom, hr.bottom);
            }
            return {top: r.top, headerBottom, name: (el.getAttribute('aria-label') || el.innerText || '').slice(0, 30)};
        }""")
        if info and info["top"] < info["headerBottom"] - 1:
            covered.append(info)
    assert not covered, f"focus hidden under sticky header: {covered[:3]}"


def test_new_controls_tap_targets_and_no_overflow(page, live):
    _seed_rhythms(live)
    page.goto("/pantry")
    assert_no_overflow(page, 390, "pantry with restock box")
    bad = small_targets(page)
    assert not bad, f"pantry small tap targets: {bad}"
    # Trip with Done shopping link and an Undo toast.
    page.goto("/trip")
    add_from_bar(page, "Candles", kind="once")
    add_from_bar(page, "Matches", kind="once")
    swap(page, page.get_by_role("button", name="Check off Candles"))
    assert_no_overflow(page, 390, "trip with done shopping")
    bad = small_targets(page)
    assert not bad, f"trip small tap targets: {bad}"
    swap(page, page.get_by_role("button", name="Remove Matches from trip"))
    bad = small_targets(page)
    assert not bad, f"trip with undo toast small tap targets: {bad}"


@pytest.mark.parametrize("width,height", [(320, 568)])
def test_small_phone_new_screens(browser, live, width, height):
    context, page = _new_page(browser, live, width, height)
    try:
        _seed_rhythms(live)
        page.goto("/pantry")
        assert_no_overflow(page, width, "small pantry with restock box")
        shot(page, "small-pantry-restock")
        bad = small_targets(page)
        assert not bad, f"small pantry tap targets: {bad}"

        page.goto("/receipts")
        assert_no_overflow(page, width, "small receipts")
        shot(page, "small-receipts")
        page.get_by_label("Receipt text (you can also type or paste it)").fill(_receipt_text())
        with page.expect_navigation():
            page.get_by_role("button", name="Review").click()
        assert_no_overflow(page, width, "small receipt review")
        shot(page, "small-receipt-review")

        with live.app.app_context():
            services.add_item("Very long product name for testing wrapping", True, True)
        choose_store_by_typing(page, "Corner Market With A Rather Long Name")
        swap(page, page.get_by_role("button", name="Check off Very long product name for testing wrapping"))
        sheet = page.locator("#aisle-picker")
        expect(sheet).to_be_visible()
        assert_no_overflow(page, width, "small aisle panel")
        shot(page, "small-aisle-panel")
        bad = small_targets(page, "#aisle-picker")
        assert not bad, f"small aisle panel tap targets: {bad}"
        expect(sheet.get_by_role("link", name="Skip")).to_be_in_viewport()
        expect(page.get_by_label("Another aisle or section")).to_be_in_viewport()
        sb = sheet.bounding_box()
        assert sb["height"] <= height * 0.7, f"aisle panel takes {sb['height']}px of {height}"
    finally:
        context.close()


def test_connection_error_message_when_server_unreachable(page, live):
    page.goto("/trip")
    add_from_bar(page, "Candles", kind="once")
    # Let the add bar's delayed suggestion lookup finish first: any later
    # successful request hides the message by design.
    page.wait_for_timeout(400)
    page.route("**/trip-items/**", lambda route: route.abort("internetdisconnected"))
    page.get_by_role("button", name="Check off Candles").click()
    msg = page.locator("#connection-message")
    expect(msg).to_be_visible()
    expect(msg).to_contain_text("Couldn't reach the app")
    shot(page, "connection-error")
    # The tap did nothing on the server.
    with live.app.app_context():
        assert PurchaseHistory.query.count() == 0
    # Retrying when the connection is back hides the message.
    page.unroute("**/trip-items/**")
    swap(page, page.get_by_role("button", name="Check off Candles"))
    expect(msg).to_be_hidden()


def test_connection_error_on_pantry_restock_buttons(page, live):
    _seed_rhythms(live)
    page.goto("/pantry")
    page.route("**/not-yet", lambda route: route.abort("internetdisconnected"))
    page.get_by_role("button", name="Not yet: Milk").click()
    expect(page.locator("#connection-message")).to_be_visible()
    # The button is usable again (not stuck disabled).
    expect(page.get_by_role("button", name="Not yet: Milk")).to_be_enabled()


def test_receipt_review_save_button_clear_of_nav(page, live):
    _review(page, _receipt_text())
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    save = page.get_by_role("button", name="Save purchases")
    expect(save).to_be_in_viewport()
    b = save.bounding_box()
    assert b["y"] + b["height"] <= bottom_stack_top(page) + 1, "Save purchases is behind the tabs"
    shot(page, "receipt-review-bottom")


def test_auto_add_can_be_turned_off_when_nothing_is_due(page, live):
    """Once on, the setting should still be reachable to turn it off,
    even when nothing is currently suggested."""
    _seed_rhythms(live)
    page.goto("/pantry")
    old = page.locator("#page-content").element_handle()
    page.get_by_label("Add these to each new trip automatically").check()
    page.wait_for_function("el => !el.isConnected", arg=old)
    settle(page)
    for name in ("Milk", "Eggs", "Coffee"):
        swap(page, page.get_by_role("button", name=f"Not yet: {name}"))
    expect(page.get_by_label("Add these to each new trip automatically")).to_have_count(1)
