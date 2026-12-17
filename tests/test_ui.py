"""Mobile UI tests (Playwright, 390x844) for the Stage 1 Pantry/Trip loop.

Each test gets a fresh app + temp DB via the `live_server` fixture from
conftest.py. Data is added through the UI, like a real user would.
Screenshots go to screenshots/ui-*.png.
"""

import os
import re

import pytest
from playwright.sync_api import expect

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(PROJECT_ROOT, "screenshots")
MIN_TAP = 44


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def page(browser, live_server):
    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        is_mobile=True,
        has_touch=True,
        device_scale_factor=2,
        base_url=live_server,
    )
    pg = context.new_page()
    pg.set_default_timeout(10_000)
    yield pg
    context.close()


def shot(page, name, full_page=True):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"ui-{name}.png"), full_page=full_page)


def status(page):
    return page.locator("#page-content [role=status]")


def alert(page):
    return page.locator("#page-content [role=alert]")


def set_marker(page):
    page.evaluate("window.__noReload = 'still-here'")


def assert_no_reload(page):
    assert page.evaluate("window.__noReload") == "still-here", "page did a full reload"


def add_item(page, name, kind="staple"):
    """Type a name, choose Staple / Just this once, tap Add, wait for the swap."""
    page.get_by_label("Item name").fill(name)
    label = "Staple" if kind == "staple" else "Just this once"
    page.locator("label", has_text=label).click()
    old = page.locator("#page-content").element_handle()
    page.get_by_role("button", name="Add", exact=True).click()
    # The whole section is swapped: wait until the old node is detached.
    page.wait_for_function("el => !el.isConnected", arg=old)


def pantry_row(page, name):
    return page.locator("#page-content li").filter(
        has=page.locator("p.font-medium", has_text=re.compile(rf"^{re.escape(name)}$"))
    )


def tap_and_wait_swap(page, locator):
    old = page.locator("#page-content").element_handle()
    locator.click()
    page.wait_for_function("el => !el.isConnected", arg=old)


def running_low(page, name):
    tap_and_wait_swap(page, pantry_row(page, name).get_by_role("button", name="Running low"))


def check_off(page, name):
    tap_and_wait_swap(page, page.get_by_role("button", name=f"Check off {name}"))


VIEWPORT_W = 390

# In mobile emulation Chrome widens the layout viewport to fit overflowing
# content, so innerWidth alone is not trustworthy: compare against the
# device width (390) and also list elements whose box sticks out past it
# or whose text overflows its own box.
OVERFLOW_JS = """
(vw) => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0) continue;
    const st = getComputedStyle(el);
    if (st.position === 'fixed') continue;
    const sticksOut = r.right > vw + 1;
    const textOverflow = el.scrollWidth > el.clientWidth + 1 && st.overflowX === 'visible'
                         && el.clientWidth > 0;
    if (sticksOut || textOverflow) {
      out.push({tag: el.tagName.toLowerCase(), text: (el.innerText || '').slice(0, 30),
                right: Math.round(r.right), scrollW: el.scrollWidth, clientW: el.clientWidth});
    }
  }
  return {sw: document.documentElement.scrollWidth, bw: document.body.scrollWidth,
          iw: window.innerWidth, offenders: out.slice(0, 5)};
}
"""


def assert_no_overflow(page, where):
    m = page.evaluate(OVERFLOW_JS, VIEWPORT_W)
    ok = (m["sw"] <= VIEWPORT_W and m["bw"] <= VIEWPORT_W and m["iw"] <= VIEWPORT_W
          and not m["offenders"])
    if not ok:
        shot(page, f"overflow-{re.sub(r'[^a-z0-9]+', '-', where.lower())}")
    assert ok, f"{where}: horizontal overflow {m}"


# For each visible interactive element, report its effective tap area.
# A radio/checkbox wrapped in a <label> is tapped via the label, so we
# measure the label instead of the tiny native control.
TAP_JS = """
() => {
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary';
  const out = [];
  for (const el of document.querySelectorAll(sel)) {
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    let target = el;
    if ((el.type === 'radio' || el.type === 'checkbox') && el.closest('label')) {
      target = el.closest('label');
    }
    const r = target.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (el.closest('details:not([open])') && el.tagName !== 'SUMMARY') continue;
    const name = (el.getAttribute('aria-label') || el.innerText || el.value ||
                  el.placeholder || el.name || el.tagName).trim().replace(/\\s+/g, ' ');
    out.push({tag: el.tagName.toLowerCase(), name: name.slice(0, 40),
              w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10});
  }
  return out;
}
"""


def small_targets(page):
    return [t for t in page.evaluate(TAP_JS) if t["w"] < MIN_TAP or t["h"] < MIN_TAP]


def setup_mid_trip(page):
    """Pantry: Milk, Eggs, Bread staples; Milk+Eggs on trip; Eggs bought."""
    page.goto("/pantry")
    for name in ["Milk", "Eggs", "Bread"]:
        add_item(page, name)
    running_low(page, "Milk")
    running_low(page, "Eggs")
    page.goto("/trip")
    add_item(page, "Birthday candles", kind="once")
    check_off(page, "Eggs")


# ---------------------------------------------------------------------------
# Pantry flows
# ---------------------------------------------------------------------------


def test_empty_states_pantry_and_trip(page):
    page.goto("/pantry")
    expect(page.get_by_text("No staples yet.")).to_be_visible()
    assert_no_overflow(page, "empty pantry")
    shot(page, "pantry-empty")
    page.get_by_role("link", name="Trip").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    expect(page.get_by_role("button", name="Finish trip")).to_have_count(0)
    assert_no_overflow(page, "empty trip")
    shot(page, "trip-empty")


def test_add_staple_in_pantry_without_reload(page):
    page.goto("/pantry")
    set_marker(page)
    add_item(page, "Oat Milk")
    expect(status(page)).to_contain_text("Added Oat Milk to your pantry.")
    expect(pantry_row(page, "Oat Milk")).to_have_count(1)
    expect(pantry_row(page, "Oat Milk")).to_contain_text("Other")
    expect(pantry_row(page, "Oat Milk").get_by_role("button", name="Running low")).to_be_visible()
    # Input is cleared for the next item.
    expect(page.get_by_label("Item name")).to_have_value("")
    assert_no_reload(page)
    # Staple added from Pantry is NOT put on the trip.
    page.goto("/trip")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()


def test_duplicate_different_case_is_not_duplicated(page):
    page.goto("/pantry")
    add_item(page, "Milk")
    add_item(page, "  mILK  ")
    expect(status(page)).to_contain_text("Milk is already in your pantry.")
    expect(page.locator("#page-content li")).to_have_count(1)
    expect(pantry_row(page, "Milk")).to_have_count(1)  # original display name kept
    shot(page, "pantry-duplicate-message")


def test_empty_input_is_blocked_by_browser_and_nothing_changes(page):
    page.goto("/pantry")
    set_marker(page)
    page.get_by_role("button", name="Add", exact=True).click()
    # Native "required" validation blocks submit; the user sees the browser bubble.
    missing = page.get_by_label("Item name").evaluate("el => el.validity.valueMissing")
    assert missing is True
    expect(page.get_by_text("No staples yet.")).to_be_visible()
    assert_no_reload(page)


def test_whitespace_only_shows_friendly_server_message(page):
    page.goto("/pantry")
    set_marker(page)
    # "required" does not reject spaces, so this reaches the server.
    page.get_by_label("Item name").fill("     ")
    tap_and_wait_swap(page, page.get_by_role("button", name="Add", exact=True))
    expect(alert(page)).to_contain_text("Please type an item name.")
    expect(page.get_by_text("No staples yet.")).to_be_visible()
    assert_no_reload(page)
    shot(page, "pantry-whitespace-error")


def test_server_validation_surfaces_when_html_validation_bypassed(page):
    page.goto("/trip")
    # Bypass required/maxlength, as a user with an old browser or a tamperer would.
    page.evaluate("""() => {
        const i = document.getElementById('new-item-name');
        i.removeAttribute('required'); i.removeAttribute('maxlength');
    }""")
    tap_and_wait_swap(page, page.get_by_role("button", name="Add", exact=True))
    expect(alert(page)).to_contain_text("Please type an item name.")

    page.evaluate("""() => {
        const i = document.getElementById('new-item-name');
        i.removeAttribute('required'); i.removeAttribute('maxlength');
    }""")
    page.get_by_label("Item name").fill("x" * 101)
    tap_and_wait_swap(page, page.get_by_role("button", name="Add", exact=True))
    expect(alert(page)).to_contain_text("too long")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()


def test_running_low_puts_item_on_trip_and_pantry_shows_on_trip(page):
    page.goto("/pantry")
    add_item(page, "Bread")
    set_marker(page)
    running_low(page, "Bread")
    row = pantry_row(page, "Bread")
    expect(row).to_contain_text("On trip")
    expect(row.get_by_role("button", name="Running low")).to_have_count(0)
    expect(status(page)).to_contain_text("Added Bread to your trip.")
    assert_no_reload(page)
    shot(page, "pantry-on-trip")
    page.get_by_role("link", name="Trip").click()
    expect(page.get_by_role("button", name="Check off Bread")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Bread")).to_have_count(1)


def test_one_off_from_pantry_goes_to_trip_only(page):
    page.goto("/pantry")
    add_item(page, "Party hats", kind="once")
    expect(status(page)).to_contain_text("Added Party hats to your trip.")
    expect(page.get_by_text("No staples yet.")).to_be_visible()  # not in pantry
    page.goto("/trip")
    expect(page.get_by_role("button", name="Check off Party hats")).to_be_visible()


def test_one_off_and_staple_from_trip(page):
    page.goto("/trip")
    set_marker(page)
    add_item(page, "Balloons", kind="once")
    expect(page.get_by_role("button", name="Check off Balloons")).to_be_visible()
    add_item(page, "Butter", kind="staple")
    expect(page.get_by_role("button", name="Check off Butter")).to_be_visible()
    expect(page.locator("#page-content")).to_contain_text("0 of 2 done")
    assert_no_reload(page)
    page.goto("/pantry")
    expect(pantry_row(page, "Butter")).to_contain_text("On trip")
    expect(pantry_row(page, "Balloons")).to_have_count(0)


def test_check_off_moves_to_bottom_with_strikethrough_then_undo(page):
    page.goto("/pantry")
    for name in ["Apples", "Bananas", "Cheese"]:
        add_item(page, name)
        running_low(page, name)
    page.goto("/trip")
    set_marker(page)
    check_off(page, "Apples")
    expect(status(page)).to_contain_text("Got Apples.")
    expect(page.get_by_role("button", name="Check off Apples")).to_have_count(0)
    cart = page.locator("#page-content ul").last
    bought = cart.locator("li", has_text="Apples")
    expect(bought).to_be_visible()
    expect(page.get_by_role("heading", name="In the cart")).to_be_visible()
    # Bought item sits below every item still to buy.
    apples_y = bought.bounding_box()["y"]
    for name in ["Bananas", "Cheese"]:
        assert page.get_by_role("button", name=f"Check off {name}").bounding_box()["y"] < apples_y
    deco = bought.locator(".line-through").evaluate(
        "el => getComputedStyle(el).textDecorationLine")
    assert "line-through" in deco
    # Not colour alone: tick icon + "Bought:" text for screen readers.
    expect(bought).to_contain_text("✓")
    expect(bought.locator(".sr-only")).to_have_text("Bought:")
    expect(page.locator("#page-content")).to_contain_text("1 of 3 done")
    shot(page, "trip-checked-off")

    page.get_by_role("link", name="Pantry").click()
    expect(pantry_row(page, "Apples")).to_contain_text("Bought")
    expect(pantry_row(page, "Bananas")).to_contain_text("On trip")

    page.get_by_role("link", name="Trip").click()
    set_marker(page)
    tap_and_wait_swap(page, page.locator("li", has_text="Apples").get_by_role("button", name="Undo"))
    expect(status(page)).to_contain_text("Apples is back on your list.")
    expect(page.get_by_role("button", name="Check off Apples")).to_be_visible()
    expect(page.get_by_role("heading", name="In the cart")).to_have_count(0)
    expect(page.locator("#page-content")).to_contain_text("0 of 3 done")
    assert_no_reload(page)
    page.get_by_role("link", name="Pantry").click()
    expect(pantry_row(page, "Apples")).to_contain_text("On trip")


def test_remove_from_trip(page):
    page.goto("/pantry")
    add_item(page, "Rice")
    running_low(page, "Rice")
    page.goto("/trip")
    set_marker(page)
    tap_and_wait_swap(page, page.get_by_role("button", name="Remove Rice from trip"))
    expect(status(page)).to_contain_text("Removed Rice from this trip.")
    expect(page.get_by_role("button", name="Check off Rice")).to_have_count(0)
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    assert_no_reload(page)
    page.goto("/pantry")
    expect(pantry_row(page, "Rice").get_by_role("button", name="Running low")).to_be_visible()


def test_finish_trip_with_carry_over(page):
    setup_mid_trip(page)
    expect(page.get_by_label(re.compile("Carry 2 unchecked items"))).to_be_checked()
    set_marker(page)
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(status(page)).to_contain_text("Trip finished. You bought 1 item. 2 carried")
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Birthday candles")).to_be_visible()
    expect(page.get_by_role("heading", name="In the cart")).to_have_count(0)
    assert_no_reload(page)
    shot(page, "trip-after-finish-carry-over")
    page.goto("/pantry")
    expect(pantry_row(page, "Eggs").get_by_role("button", name="Running low")).to_be_visible()
    expect(pantry_row(page, "Milk")).to_contain_text("On trip")


def test_finish_trip_without_carry_over_shows_empty_state(page):
    setup_mid_trip(page)
    page.get_by_label(re.compile("Carry 2 unchecked items")).uncheck()
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(status(page)).to_contain_text("Trip finished. You bought 1 item.")
    expect(status(page)).not_to_contain_text("carried")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    expect(page.get_by_role("button", name="Finish trip")).to_have_count(0)
    shot(page, "trip-finished-empty")
    page.goto("/pantry")
    for name in ["Milk", "Eggs", "Bread"]:
        expect(pantry_row(page, name).get_by_role("button", name="Running low")).to_be_visible()


def test_finish_trip_with_everything_bought_has_no_carry_checkbox(page):
    page.goto("/trip")
    add_item(page, "Soap", kind="once")
    check_off(page, "Soap")
    expect(page.get_by_label(re.compile("Carry"))).to_have_count(0)
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(status(page)).to_contain_text("You bought 1 item.")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()


def test_reload_mid_trip_keeps_state(page):
    setup_mid_trip(page)
    page.reload()
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    expect(page.get_by_role("button", name="Check off Birthday candles")).to_be_visible()
    expect(page.locator("li", has_text="Eggs").locator(".line-through")).to_be_visible()
    expect(page.locator("#page-content")).to_contain_text("1 of 3 done")
    assert_no_overflow(page, "trip mid-trip")
    shot(page, "trip-mid-trip")
    page.goto("/pantry")
    expect(pantry_row(page, "Milk")).to_contain_text("On trip")
    expect(pantry_row(page, "Eggs")).to_contain_text("Bought")
    assert_no_overflow(page, "pantry mid-trip")
    shot(page, "pantry-mid-trip")


# ---------------------------------------------------------------------------
# Edit / remove staple
# ---------------------------------------------------------------------------


def test_edit_staple_name_and_category(page):
    page.goto("/pantry")
    add_item(page, "Yogurt")
    add_item(page, "Cream")
    row = pantry_row(page, "Yogurt")
    row.locator("summary", has_text="Edit").click()
    expect(row.get_by_role("button", name="Save")).to_be_visible()
    assert_no_overflow(page, "pantry edit open")
    shot(page, "pantry-edit-open")
    row.get_by_label("Name").fill("Greek Yogurt")
    row.get_by_label("Category").select_option("Dairy")
    set_marker(page)
    tap_and_wait_swap(page, row.get_by_role("button", name="Save"))
    expect(status(page)).to_contain_text("Saved Greek Yogurt.")
    expect(pantry_row(page, "Greek Yogurt")).to_contain_text("Dairy")
    expect(pantry_row(page, "Yogurt")).to_have_count(0)
    assert_no_reload(page)

    # Renaming onto an existing name is refused with a friendly message.
    row = pantry_row(page, "Cream")
    row.locator("summary", has_text="Edit").click()
    row.get_by_label("Name").fill("greek yogurt")
    tap_and_wait_swap(page, row.get_by_role("button", name="Save"))
    expect(alert(page)).to_contain_text("You already have an item called Greek Yogurt.")
    expect(pantry_row(page, "Cream")).to_have_count(1)


def test_remove_staple(page):
    page.goto("/pantry")
    add_item(page, "Tofu")
    add_item(page, "Jam")
    row = pantry_row(page, "Tofu")
    row.locator("summary", has_text="Edit").click()
    set_marker(page)
    tap_and_wait_swap(page, row.get_by_role("button", name="Remove from pantry"))
    expect(status(page)).to_contain_text("Removed Tofu from your pantry.")
    expect(pantry_row(page, "Tofu")).to_have_count(0)
    expect(pantry_row(page, "Jam")).to_have_count(1)
    assert_no_reload(page)
    # Never need to retype: re-adding the same name restores it, no duplicate.
    add_item(page, "TOFU")
    expect(pantry_row(page, "Tofu")).to_have_count(1)


# ---------------------------------------------------------------------------
# Layout: long names, emoji, overflow, nav overlap
# ---------------------------------------------------------------------------


def test_long_and_emoji_names_do_not_break_layout(page):
    long_name = "W" * 100  # worst case: no spaces to wrap on
    emoji = "👨‍🍳 Crème brûlée 🍮 日本茶"
    page.goto("/pantry")
    add_item(page, long_name)
    add_item(page, emoji)
    expect(pantry_row(page, emoji)).to_have_count(1)
    expect(pantry_row(page, long_name)).to_have_count(1)
    assert_no_overflow(page, "pantry long name")
    # Running low button stays on screen next to the long name.
    btn = pantry_row(page, long_name).get_by_role("button", name="Running low").bounding_box()
    assert btn["x"] + btn["width"] <= 390, btn
    shot(page, "pantry-long-emoji")
    running_low(page, long_name)
    running_low(page, emoji)
    page.goto("/trip")
    assert_no_overflow(page, "trip long name")
    x_btn = page.get_by_role("button", name=f"Remove {long_name} from trip").bounding_box()
    assert x_btn["x"] + x_btn["width"] <= 390, x_btn
    check_off(page, long_name)
    assert_no_overflow(page, "trip long name bought")
    undo = page.locator("li", has_text=long_name).get_by_role("button", name="Undo").bounding_box()
    assert undo["x"] + undo["width"] <= 390, undo
    shot(page, "trip-long-emoji")


def _scroll_to_bottom_and_check_nav(page, last_locator, where):
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_function(
        "() => Math.ceil(window.scrollY + window.innerHeight) >= "
        "document.documentElement.scrollHeight - 1")
    nav_top = page.locator("nav").bounding_box()["y"]
    last = last_locator.bounding_box()
    assert last["y"] + last["height"] <= nav_top, (
        f"{where}: last element bottom {last['y'] + last['height']} under nav top {nav_top}")


def test_bottom_nav_does_not_cover_last_item(page):
    page.goto("/pantry")
    for i in range(12):
        add_item(page, f"Staple {i:02d}")
    _scroll_to_bottom_and_check_nav(page, page.locator("#page-content li").last, "pantry")
    shot(page, "pantry-scrolled-bottom", full_page=False)
    for i in range(12):
        running_low(page, f"Staple {i:02d}")
    page.goto("/trip")
    check_off(page, "Staple 00")
    _scroll_to_bottom_and_check_nav(
        page, page.get_by_role("button", name="Finish trip"), "trip")
    shot(page, "trip-scrolled-bottom", full_page=False)


# ---------------------------------------------------------------------------
# Accessibility / tap targets
# ---------------------------------------------------------------------------


def test_tap_targets_at_least_44px_on_every_screen(page):
    setup_mid_trip(page)
    problems = {}
    page.goto("/trip")
    problems["trip"] = small_targets(page)
    page.goto("/pantry")
    problems["pantry"] = small_targets(page)
    row = pantry_row(page, "Bread")
    row.locator("summary").click()
    expect(row.get_by_role("button", name="Save")).to_be_visible()
    problems["pantry-edit-open"] = small_targets(page)
    problems = {k: v for k, v in problems.items() if v}
    assert not problems, f"tap targets under {MIN_TAP}x{MIN_TAP}: {problems}"


def test_icon_only_buttons_have_accessible_names(page):
    setup_mid_trip(page)
    page.goto("/trip")
    nameless = page.evaluate("""() => [...document.querySelectorAll('button, a[href]')]
        .filter(el => {
          const visible = (el.innerText || '').replace(/[^\\p{L}\\p{N}]/gu, '');
          return !visible && !el.getAttribute('aria-label') && !el.getAttribute('title');
        }).map(el => el.outerHTML.slice(0, 120))""")
    assert nameless == []
    expect(page.get_by_role("button", name="Remove Milk from trip")).to_have_text("✕")
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    # Nav icons are decorative and the links have text labels.
    expect(page.get_by_role("link", name="Pantry")).to_be_visible()
    expect(page.get_by_role("link", name="Trip")).to_be_visible()


def test_active_nav_tab_not_indicated_by_colour_alone(page):
    """Requirement: 'Text + icons, not colour alone'. The current tab must
    differ from the other tab by something besides text colour."""
    page.goto("/pantry")
    styles = page.evaluate("""() => [...document.querySelectorAll('nav a')].map(a => {
        const s = getComputedStyle(a);
        return {current: a.getAttribute('aria-current') === 'page',
                weight: s.fontWeight, bg: s.backgroundColor,
                border: s.borderTopWidth + s.borderTopStyle + s.borderBottomWidth + s.borderBottomStyle,
                deco: s.textDecorationLine, shadow: s.boxShadow, color: s.color};
    })""")
    current = next(s for s in styles if s["current"])
    other = next(s for s in styles if not s["current"])
    non_colour_keys = ["weight", "bg", "border", "deco", "shadow"]
    differs = [k for k in non_colour_keys if current[k] != other[k]]
    shot(page, "nav-active-tab", full_page=False)
    assert differs, (
        "Active bottom-nav tab differs from the inactive one only by text colour "
        f"({current['color']} vs {other['color']}); no weight/background/underline/indicator.")


def test_every_screen_has_no_horizontal_overflow(page):
    setup_mid_trip(page)
    for url in ["/pantry", "/trip", "/nope-404"]:
        page.goto(url)
        assert_no_overflow(page, url)
    page.goto("/pantry")
    # 100-char name with spaces, typed into the input (maxlength allows exactly 100).
    name = ("Extra virtuous olive oil " * 4)[:100].strip()
    add_item(page, name)
    assert_no_overflow(page, "pantry 100 chars")
    page.goto("/trip")
    add_item(page, ("Z" * 100), kind="once")
    assert_no_overflow(page, "trip 100 chars")


def test_feedback_message_wraps_long_unbroken_name_in_pantry(page):
    """The green/red feedback banner must wrap a 100-char name with no spaces,
    like the list rows do, instead of widening the whole page."""
    page.goto("/pantry")
    add_item(page, "W" * 100)
    expect(status(page)).to_contain_text("Added WWW")
    banner = status(page).bounding_box()
    assert banner["x"] + banner["width"] <= VIEWPORT_W
    assert_no_overflow(page, "pantry banner long unbroken name")


# ===========================================================================
# ===========================================================================
# Stage 2: Trip mode UI (fixed add bar, autocomplete, progress, sticky
# category headers, toasts, loading/empty states, three screen sizes).
# Reuses the Stage 1 fixtures/helpers above. Screenshots: screenshots/ui2-*.png
# ===========================================================================
# ===========================================================================

import time  # noqa: E402

CATEGORY_ORDER = ["Produce", "Dairy", "Meat", "Frozen", "Bakery", "Pantry", "Snacks",
                  "Drinks", "Household", "Personal Care", "Other"]
SIZES = {"phone": (390, 844), "small": (320, 568), "desktop": (1280, 800)}


@pytest.fixture
def make_page(browser, live_server):
    """Extra pages on the SAME live server (same DB) at other screen sizes."""
    contexts = []

    def _make(width, height):
        mobile = width < 768
        ctx = browser.new_context(viewport={"width": width, "height": height},
                                  is_mobile=mobile, has_touch=mobile,
                                  device_scale_factor=2 if mobile else 1,
                                  base_url=live_server)
        contexts.append(ctx)
        pg = ctx.new_page()
        pg.set_default_timeout(10_000)
        return pg

    yield _make
    for ctx in contexts:
        ctx.close()


def shot2(page, name, full_page=False):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"ui2-{name}.png"), full_page=full_page)


def name_input(page):
    return page.get_by_label("Item name")


def toast(page):
    return page.locator("#page-content .toast")


def bottom_stack(page):
    """The fixed container holding [add bar][nav]."""
    return page.locator("#add-form").locator("xpath=..")


def suggestion_buttons(page):
    return page.locator("#suggestions button")


def suggestion_names(page):
    return page.locator("#suggestions button > span:first-child")


def bottom_of(b):
    return b["y"] + b["height"]


def overlaps(a, b):
    return not (bottom_of(a) <= b["y"] or bottom_of(b) <= a["y"]
                or a["x"] + a["width"] <= b["x"] or b["x"] + b["width"] <= a["x"])


def scroll_to_end(page):
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_function(
        "() => Math.ceil(window.scrollY + window.innerHeight) >= "
        "document.documentElement.scrollHeight - 1")


def press_enter_add(page, text):
    """Type into the add bar and press Enter; wait for the list swap."""
    name_input(page).fill(text)
    old = page.locator("#page-content").element_handle()
    name_input(page).press("Enter")
    page.wait_for_function("el => !el.isConnected", arg=old)


def type_for_suggestions(page, text, expected_names):
    name_input(page).fill(text)
    expect(suggestion_names(page)).to_have_text(expected_names)


def set_category(page, name, category):
    """Pantry edit panel: choose a category and submit with Enter in the Name
    field (keyboard submit, so setup does not depend on the Save button being
    tappable; that is tested separately)."""
    row = pantry_row(page, name)
    row.locator("summary").click()
    row.get_by_label("Category").select_option(category)
    old = page.locator("#page-content").element_handle()
    row.get_by_label("Name").press("Enter")
    page.wait_for_function("el => !el.isConnected", arg=old)


def assert_no_overflow_at(page, width, where):
    m = page.evaluate(OVERFLOW_JS, width)
    ok = m["sw"] <= width and m["bw"] <= width and m["iw"] <= width and not m["offenders"]
    if not ok:
        shot2(page, f"overflow-{width}-{re.sub(r'[^a-z0-9]+', '-', where.lower())}", True)
    assert ok, f"{where} @{width}px: horizontal overflow {m}"


def progress_state(page):
    """(text, aria-valuenow, aria-valuemax, fill width as % of the track)."""
    bar = page.get_by_role("progressbar", name="Trip progress")
    track = bar.bounding_box()
    fill = bar.locator("div").bounding_box()
    text = page.locator("#page-content p", has_text=re.compile(r"^\d+ of \d+ done$")).inner_text()
    return (text, int(bar.get_attribute("aria-valuenow")), int(bar.get_attribute("aria-valuemax")),
            100 * fill["width"] / track["width"])


def assert_progress(page, done, total):
    text, now, mx, pct = progress_state(page)
    assert text == f"{done} of {total} done", text
    assert (now, mx) == (done, total)
    assert abs(pct - 100 * done / total) <= 1.0, f"fill {pct:.1f}% for {done}/{total}"


# Items one per category, added in scrambled order, plus extras so the
# Produce and Other groups have several rows.
CATEGORY_ITEMS = [
    ("Soap", "Household"), ("Apples", "Produce"), ("Crisps", "Snacks"),
    ("Milk", "Dairy"), ("Steak", "Meat"), ("Bagels", "Bakery"), ("Ice cream", "Frozen"),
    ("Rice", "Pantry"), ("Juice", "Drinks"), ("Shampoo", "Personal Care"),
    ("Bananas", "Produce"), ("Carrots", "Produce"), ("Dates", "Produce"),
    ("Eggplant", "Produce"), ("Figs", "Produce"),
]


def setup_category_trip(page, extra_other=3):
    """A long trip with every category: staples added from Trip (so they go
    on the trip), categories set in Pantry, plus a few one-offs (Other)."""
    page.goto("/trip")
    for name, _ in CATEGORY_ITEMS:
        add_item(page, name)
    for i in range(extra_other):
        add_item(page, f"Zz one-off {i}", kind="once")
    page.goto("/pantry")
    for name, category in CATEGORY_ITEMS:
        set_category(page, name, category)
    page.goto("/trip")


# ---------------------------------------------------------------------------
# Fixed add bar: position, scrolling, nothing covered
# ---------------------------------------------------------------------------


def test_s2_add_bar_fixed_above_nav_while_scrolling(page):
    setup_category_trip(page)
    vh = 844
    positions = []
    for y in [0, 400, 10_000]:
        page.evaluate(f"window.scrollTo(0, {y})")
        page.wait_for_function(f"() => Math.abs(window.scrollY - Math.min({y}, "
                               "document.documentElement.scrollHeight - innerHeight)) < 2")
        form = page.locator("#add-form").bounding_box()
        nav = page.locator("nav").bounding_box()
        positions.append((round(form["y"]), round(nav["y"])))
        assert bottom_of(form) <= nav["y"] + 0.5, "add bar must sit above the nav"
        assert abs(bottom_of(nav) - vh) <= 1, f"nav not at screen bottom: {nav}"
        # The input and Add button are fully on screen (thumb zone).
        inp = name_input(page).bounding_box()
        assert inp["y"] >= vh / 2 and bottom_of(inp) <= vh
    assert page.evaluate("window.scrollY") > 400, "list should be long enough to scroll"
    assert len(set(positions)) == 1, f"add bar/nav moved while scrolling: {positions}"


def _assert_last_things_clear(page, things, where):
    scroll_to_end(page)
    stack_top = bottom_stack(page).bounding_box()["y"]
    for label, loc in things:
        b = loc.bounding_box()
        assert b["y"] >= 0 and bottom_of(b) <= stack_top + 0.5, (
            f"{where}: {label} bottom {bottom_of(b):.0f} is under the add bar (top {stack_top:.0f})")
        t = toast(page)
        if t.count() and t.is_visible():
            tb = t.bounding_box()
            assert not overlaps(b, tb), f"{where}: {label} {b} is covered by the toast {tb}"


def test_s2_last_item_and_finish_button_clear_of_bar_and_nav(page):
    setup_category_trip(page)
    check_off(page, "Apples")
    last_bought = page.locator("#page-content ul").last.locator("li").last
    finish = page.get_by_role("button", name="Finish trip")
    # Wait for the success toast from check-off to fade, then measure with no toast.
    expect(toast(page)).to_be_hidden(timeout=8000)
    _assert_last_things_clear(page, [("last cart item", last_bought), ("Finish trip", finish)],
                              "trip, no toast")
    # Last to-buy row (before the cart) can be brought into view too.
    last_to_buy = page.locator("#page-content li", has=page.get_by_role(
        "button", name=re.compile("^Check off"))).last
    last_to_buy.scroll_into_view_if_needed()
    b, stack_top = last_to_buy.bounding_box(), bottom_stack(page).bounding_box()["y"]
    assert bottom_of(b) <= stack_top + 0.5
    shot2(page, "trip-scrolled-bottom")


def test_s2_toast_does_not_cover_last_item_or_finish_button(page):
    """With a toast on screen (the error toast stays until the next action),
    scrolling to the end must still show the last item and Finish trip."""
    setup_mid_trip(page)
    for i in range(8):
        add_item(page, f"Extra {i}", kind="once")
    last_bought = page.locator("#page-content ul").last.locator("li").last
    finish = page.get_by_role("button", name="Finish trip")
    # Success toast (fresh, still opaque).
    add_item(page, "Extra 9", kind="once")
    expect(toast(page)).to_be_visible()
    scroll_to_end(page)
    shot2(page, "trip-bottom-with-success-toast")
    _assert_last_things_clear(page, [("last cart item", last_bought), ("Finish trip", finish)],
                              "trip + success toast")
    # Error toast (persists).
    add_item(page, "   ")
    expect(alert(page)).to_be_visible()
    shot2(page, "trip-bottom-with-error-toast")
    _assert_last_things_clear(page, [("last cart item", last_bought), ("Finish trip", finish)],
                              "trip + error toast")
    # Pantry: last row with a toast showing.
    page.goto("/pantry")
    add_item(page, "   ")
    expect(alert(page)).to_be_visible()
    _assert_last_things_clear(page, [("last pantry row", page.locator("#page-content li").last)],
                              "pantry + error toast")


# ---------------------------------------------------------------------------
# Adding: Enter, clearing, error keeps text, kind remembered, focus
# ---------------------------------------------------------------------------


def test_s2_enter_adds_clears_and_keeps_focus(page):
    page.goto("/trip")
    set_marker(page)
    name_input(page).click()
    press_enter_add(page, "Lemons")
    expect(page.get_by_role("button", name="Check off Lemons")).to_be_visible()
    expect(name_input(page)).to_have_value("")
    expect(name_input(page)).to_be_focused()
    # Next item straight away, no re-tap of the box.
    page.keyboard.type("Limes")
    old = page.locator("#page-content").element_handle()
    page.keyboard.press("Enter")
    page.wait_for_function("el => !el.isConnected", arg=old)
    expect(page.get_by_role("button", name="Check off Limes")).to_be_visible()
    expect(name_input(page)).to_have_value("")
    expect(name_input(page)).to_be_focused()
    assert_no_reload(page)


def test_s2_validation_error_keeps_typed_text(page):
    page.goto("/trip")
    press_enter_add(page, "   ")
    expect(alert(page)).to_contain_text("Please type an item name.")
    expect(name_input(page)).to_have_value("   ")
    expect(name_input(page)).to_be_focused()
    # Server-side 100-char limit (bypass maxlength like a stale page could).
    page.evaluate("document.getElementById('new-item-name').removeAttribute('maxlength')")
    too_long = "Q" * 101
    press_enter_add(page, too_long)
    expect(alert(page)).to_be_visible()
    expect(name_input(page)).to_have_value(too_long)
    expect(page.get_by_role("button", name=re.compile("^Check off"))).to_have_count(0)


def test_s2_kind_choice_remembered_between_adds(page):
    page.goto("/trip")
    page.locator("label", has_text="Just this once").click()
    once = page.get_by_role("radio", name="Just this once")
    for name in ["Cake", "Candles", "Balloons"]:
        press_enter_add(page, name)  # no re-tap of the toggle
        expect(once).to_be_checked()
    page.goto("/pantry")
    # None of them became staples.
    for name in ["Cake", "Candles", "Balloons"]:
        expect(pantry_row(page, name)).to_have_count(0)
    page.goto("/trip")
    page.locator("label", has_text="Staple").first.click()
    for name in ["Tea", "Coffee"]:
        press_enter_add(page, name)
        expect(page.get_by_role("radio", name="Staple")).to_be_checked()
    page.goto("/pantry")
    for name in ["Tea", "Coffee"]:
        expect(pantry_row(page, name)).to_have_count(1)


# ---------------------------------------------------------------------------
# Autocomplete
# ---------------------------------------------------------------------------


def test_s2_autocomplete_case_insensitive_prefix_first(page):
    page.goto("/pantry")
    for name in ["Salami", "Jasmine rice", "Milk", "Mint sauce", "Bread"]:
        add_item(page, name)
    add_item(page, "Miso paste", kind="once")
    type_for_suggestions(page, "mI", ["Milk", "Mint sauce", "Miso paste", "Jasmine rice", "Salami"])
    expect(page.locator("#suggestions")).to_be_visible()
    # Suggestions pop up above the add bar, fully on screen, full width-ish.
    sug = page.locator("#suggestions ul").bounding_box()
    form = page.locator("#add-form").bounding_box()
    assert bottom_of(sug) <= form["y"] + 8 and sug["y"] >= 0, (sug, form)
    shot2(page, "autocomplete-open")
    type_for_suggestions(page, "MILK", ["Milk"])
    type_for_suggestions(page, "SAL", ["Salami"])
    # Clearing the box hides suggestions.
    name_input(page).fill("")
    expect(suggestion_buttons(page)).to_have_count(0)


def test_s2_autocomplete_max_six_and_includes_past_one_offs(page):
    page.goto("/pantry")
    for i in range(1, 9):
        add_item(page, f"Tea {i}")
    expect(page.locator("#page-content li")).to_have_count(8)
    name_input(page).fill("tea")
    expect(suggestion_buttons(page)).to_have_count(6)
    # A one-off from a finished trip is still suggested.
    page.goto("/trip")
    add_item(page, "Birthday candles", kind="once")
    page.get_by_role("checkbox").uncheck()
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(page.get_by_text("Birthday candles")).to_have_count(0)
    name_input(page).fill("CANDLE")
    expect(suggestion_buttons(page)).to_have_count(1)
    expect(suggestion_buttons(page)).to_contain_text("Birthday candles")
    expect(suggestion_buttons(page)).to_contain_text("Used before")


def test_s2_tapping_suggestion_adds_it_and_clears_box(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto("/pantry")
    add_item(page, "Milk")
    add_item(page, "Mint sauce")
    page.goto("/trip")
    set_marker(page)
    type_for_suggestions(page, "mil", ["Milk"])
    suggestion_buttons(page).first.tap()
    # Box and suggestions clear...
    expect(name_input(page)).to_have_value("")
    expect(suggestion_buttons(page)).to_have_count(0)
    # ...and the list must update to show the added item with a toast.
    expect(page.get_by_role("button", name="Check off Milk")).to_have_count(
        1, timeout=5000)
    expect(toast(page)).to_contain_text("Milk")
    assert not errors, f"JavaScript errors after tapping a suggestion: {errors}"
    assert_no_reload(page)
    # Tapping it again does not create a duplicate trip row.
    type_for_suggestions(page, "MIL", ["Milk"])
    suggestion_buttons(page).first.tap()
    expect(name_input(page)).to_have_value("")
    page.reload()
    expect(page.get_by_role("button", name="Check off Milk")).to_have_count(1)
    page.goto("/pantry")
    expect(pantry_row(page, "Milk")).to_have_count(1)


def test_s2_tapping_suggestion_in_pantry_updates_list(page):
    """Same flow on Pantry: a one-off from an old trip, tapped as Staple,
    should show up in the Pantry list straight away."""
    page.goto("/trip")
    add_item(page, "Gravy granules", kind="once")
    page.goto("/pantry")
    name_input(page).fill("gravy")
    expect(suggestion_buttons(page)).to_have_count(1)
    suggestion_buttons(page).first.tap()
    expect(name_input(page)).to_have_value("")
    expect(pantry_row(page, "Gravy granules")).to_have_count(1, timeout=5000)


def test_s2_suggestions_not_hidden_behind_toast(page):
    """The toast and the suggestion list both float just above the add bar.
    The error toast stays on screen, so the user then types: every suggestion
    must be visible, not painted over by the toast."""
    page.goto("/trip")
    for i in range(6):
        add_item(page, f"Staple {i:02d}")
    press_enter_add(page, "   ")
    expect(alert(page)).to_be_visible()
    name_input(page).fill("sta")
    expect(suggestion_buttons(page)).to_have_count(6)
    shot2(page, "autocomplete-under-error-toast")
    tb = alert(page).bounding_box()
    covered = [suggestion_buttons(page).nth(i).inner_text().split("\n")[0]
               for i in range(6) if overlaps(suggestion_buttons(page).nth(i).bounding_box(), tb)]
    assert not covered, f"suggestions covered by the error toast: {covered}"


# ---------------------------------------------------------------------------
# Progress, grouping, sticky headers, cart
# ---------------------------------------------------------------------------


def test_s2_progress_bar_matches_counts(page):
    page.goto("/trip")
    expect(page.get_by_role("progressbar", name="Trip progress")).to_have_count(0)
    for name in ["Apple", "Bean", "Corn", "Date"]:
        add_item(page, name, kind="once")
    assert_progress(page, 0, 4)
    check_off(page, "Apple")
    assert_progress(page, 1, 4)
    check_off(page, "Bean")
    assert_progress(page, 2, 4)
    shot2(page, "trip-mid-trip")
    tap_and_wait_swap(page, page.get_by_role("button", name="Undo Bean"))
    assert_progress(page, 1, 4)
    tap_and_wait_swap(page, page.get_by_role("button", name="Remove Corn from trip"))
    assert_progress(page, 1, 3)
    add_item(page, "Egg", kind="once")
    assert_progress(page, 1, 4)
    for name in ["Bean", "Date", "Egg"]:
        check_off(page, name)
    assert_progress(page, 4, 4)
    # All-done state.
    expect(page.get_by_text("Everything's in the cart.")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("^Check off"))).to_have_count(0)
    expect(page.get_by_role("button", name="Finish trip")).to_be_visible()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    shot2(page, "trip-all-done", full_page=True)


def test_s2_groups_in_category_order_and_cart_strikethrough(page):
    setup_category_trip(page)
    headers = page.locator("#page-content h2")
    texts = [re.sub(r"\s*·.*$", "", t).strip() for t in headers.all_inner_texts()]
    assert texts == [c.upper() for c in CATEGORY_ORDER] or texts == CATEGORY_ORDER or \
        [t.title() for t in texts] == [c.title() for c in CATEGORY_ORDER], texts
    # Count in each header matches its rows.
    produce = page.locator("#page-content h2", has_text="Produce")
    expect(produce).to_contain_text("· 6")
    # Check off two items: they leave their group and appear in the cart.
    check_off(page, "Soap")
    check_off(page, "Apples")
    expect(page.locator("#page-content h2", has_text="Household")).to_have_count(0)
    cart_header = page.locator("#page-content h2", has_text="In the cart")
    expect(cart_header).to_have_count(1)
    cart_rows = page.locator("#page-content ul").last.locator("li")
    expect(cart_rows).to_have_count(2)
    for name in ["Soap", "Apples"]:
        row = cart_rows.filter(has_text=name)
        span = row.locator("span.line-through")
        assert span.evaluate("e => getComputedStyle(e).textDecorationLine") == "line-through"
        # State shown by icon + text (not colour alone): ✓ icon, sr "Bought:", Undo label.
        expect(row).to_contain_text("✓")
        expect(row.get_by_role("button", name=f"Undo {name}")).to_have_text("Undo")
        expect(span).to_contain_text(f"Bought: {name}", use_inner_text=False)
    # Cart is after every to-buy group.
    last_group_header = headers.nth(headers.count() - 2).bounding_box()
    assert cart_header.bounding_box()["y"] > last_group_header["y"]
    texts = [re.sub(r"\s*·.*$", "", t).strip().title() for t in headers.all_inner_texts()]
    assert texts[-1] == "In The Cart"


def test_s2_group_headers_stick_to_top_while_scrolling(page):
    setup_category_trip(page)
    produce = page.locator("#page-content h2", has_text="Produce")
    produce_list = produce.locator("xpath=following-sibling::ul[1]")
    # Scroll so the Produce list is half scrolled off the top.
    top = page.evaluate("el => el.getBoundingClientRect().top + window.scrollY",
                        produce_list.element_handle())
    page.evaluate(f"window.scrollTo(0, {top} + 120)")
    page.wait_for_function(f"() => Math.abs(window.scrollY - ({top} + 120)) < 2")
    hb = produce.bounding_box()
    assert abs(hb["y"]) <= 1, f"Produce header not stuck at top: y={hb['y']}"
    # It is actually the thing painted at the top (not covered by rows).
    on_top = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).closest('h2')?.innerText || ''",
        [hb["x"] + 20, hb["y"] + hb["height"] / 2])
    assert "Produce" in on_top.title(), on_top
    shot2(page, "trip-scrolled-sticky-header")
    # Further down, the Dairy header takes over at the top.
    dairy = page.locator("#page-content h2", has_text="Dairy")
    dairy_list = dairy.locator("xpath=following-sibling::ul[1]")
    top = page.evaluate("el => el.getBoundingClientRect().top + window.scrollY",
                        dairy_list.element_handle())
    page.evaluate(f"window.scrollTo(0, {top} + 20)")
    page.wait_for_function(f"() => Math.abs(window.scrollY - ({top} + 20)) < 2")
    db_ = dairy.bounding_box()
    assert abs(db_["y"]) <= 1, f"Dairy header not stuck: {db_}"
    on_top = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).closest('h2')?.innerText || ''",
        [db_["x"] + 20, db_["y"] + db_["height"] / 2])
    assert "Dairy" in on_top.title(), on_top
    # The header's background is (near) opaque so rows scrolling beneath don't show through.
    alpha = dairy.evaluate("""e => { const m = getComputedStyle(e).backgroundColor
        .match(/[\\d.]+/g).map(Number); return m.length > 3 ? m[3] : 1; }""")
    assert alpha >= 0.9, alpha


# ---------------------------------------------------------------------------
# Toasts, loading indicator, empty states
# ---------------------------------------------------------------------------


def test_s2_success_toast_visible_then_fades_by_itself(page):
    page.goto("/trip")
    add_item(page, "Pears", kind="once")
    t0 = time.monotonic()
    t = toast(page)
    expect(t).to_be_visible()
    expect(t).to_have_attribute("role", "status")
    expect(t).to_contain_text("✓")
    b, stack_top = t.bounding_box(), bottom_stack(page).bounding_box()["y"]
    assert b["y"] >= 0 and bottom_of(b) <= stack_top, "toast must float above the add bar"
    assert float(t.evaluate("e => getComputedStyle(e).opacity")) > 0.9
    shot2(page, "toast-success")
    expect(t).to_be_hidden(timeout=8000)  # waits on visibility:hidden from the fade
    elapsed = time.monotonic() - t0
    assert 2.0 <= elapsed <= 6.0, f"toast faded after {elapsed:.1f}s"


def test_s2_error_toast_stays(page):
    page.goto("/trip")
    press_enter_add(page, "   ")
    t = alert(page)
    expect(t).to_be_visible()
    expect(t).to_contain_text("⚠️")
    shot2(page, "toast-error")
    page.wait_for_timeout(5000)  # deliberate: longer than the success fade (3.9s)
    expect(t).to_be_visible()
    assert float(t.evaluate("e => getComputedStyle(e).opacity")) > 0.9
    # The next action replaces it.
    press_enter_add(page, "Plums")
    expect(alert(page)).to_have_count(0)


def test_s2_loading_indicator_for_slow_request(page):
    page.goto("/trip")
    held = []
    page.route("**/items", lambda route: held.append(route)
               if route.request.method == "POST" else route.continue_())
    bar = page.locator("#loading-bar")
    assert float(bar.evaluate("e => getComputedStyle(e).opacity")) == 0
    name_input(page).fill("Slow bread")
    old = page.locator("#page-content").element_handle()
    page.get_by_role("button", name="Add", exact=True).click()
    expect(bar).to_have_class(re.compile(r"htmx-request"))
    page.wait_for_function("() => getComputedStyle(document.getElementById('loading-bar')).opacity === '1'")
    expect(page.get_by_role("button", name="Add", exact=True)).to_be_disabled()
    b = bar.bounding_box()
    assert b["y"] == 0 and b["width"] >= 389 and b["height"] >= 2
    shot2(page, "loading-indicator")
    assert len(held) == 1
    held[0].continue_()
    page.wait_for_function("el => !el.isConnected", arg=old)
    expect(bar).not_to_have_class(re.compile(r"htmx-request"))
    page.wait_for_function("() => getComputedStyle(document.getElementById('loading-bar')).opacity === '0'")
    expect(page.get_by_role("button", name="Check off Slow bread")).to_be_visible()


def test_s2_empty_states(page):
    page.goto("/pantry")
    expect(page.get_by_text("No staples yet.")).to_be_visible()
    shot2(page, "empty-pantry")
    page.goto("/trip")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    expect(page.get_by_role("progressbar", name="Trip progress")).to_have_count(0)
    expect(page.get_by_role("link", name="Go to Pantry")).to_be_visible()
    shot2(page, "empty-trip")
    # Finishing a trip returns to the empty state with a confirmation toast.
    add_item(page, "Rolls", kind="once")
    page.get_by_role("checkbox").uncheck()
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    expect(status(page)).to_be_visible()
    shot2(page, "empty-trip-after-finish")


# ---------------------------------------------------------------------------
# Pantry edit panel on the last rows
# ---------------------------------------------------------------------------


def _open_edit_on_last_row_and_check(page, where):
    row = page.locator("#page-content li").last
    row.locator("summary").click()
    save = row.get_by_role("button", name="Save")
    remove = row.get_by_role("button", name="Remove from pantry")
    expect(save).to_be_visible()
    scroll_to_end(page)
    stack_top = bottom_stack(page).bounding_box()["y"]
    vw = page.viewport_size["width"]
    panel = row.locator("details > div").bounding_box()
    shot2(page, f"pantry-edit-last-row-{where}")
    assert panel["x"] >= 0 and panel["x"] + panel["width"] <= vw, f"{where}: panel clipped {panel}"
    for label, loc in [("Name", row.get_by_label("Name")), ("Save", save), ("Remove", remove)]:
        b = loc.bounding_box()
        assert bottom_of(b) <= stack_top + 0.5, (
            f"{where}: edit panel {label} (bottom {bottom_of(b):.0f}) hidden under the "
            f"add bar/nav (top {stack_top:.0f}) even when scrolled to the end")


def test_s2_pantry_edit_panel_usable_on_last_row(page, make_page):
    page.goto("/pantry")
    for i in range(10):
        add_item(page, f"Staple {i:02d}")
    _open_edit_on_last_row_and_check(page, "390")


def test_s2_pantry_edit_panel_usable_on_last_row_small_phone(page, make_page):
    page.goto("/pantry")
    for i in range(6):
        add_item(page, f"Staple {i:02d}")
    small = make_page(*SIZES["small"])
    small.goto("/pantry")
    _open_edit_on_last_row_and_check(small, "320")


def test_s2_pantry_edit_panel_middle_row_usable(page):
    """Control case: the edit panel works for a row with rows below it."""
    page.goto("/pantry")
    for i in range(10):
        add_item(page, f"Staple {i:02d}")
    row = pantry_row(page, "Staple 03")
    row.locator("summary").click()
    row.get_by_label("Category").select_option("Bakery")
    set_marker(page)
    tap_and_wait_swap(page, row.get_by_role("button", name="Save"))
    expect(pantry_row(page, "Staple 03")).to_contain_text("Bakery")
    assert_no_reload(page)
    shot2(page, "pantry")


# ---------------------------------------------------------------------------
# Three screen sizes: overflow, tap targets, screenshots
# ---------------------------------------------------------------------------


def _states_to_check(pg):
    """Yield (label) after driving pg into each state worth measuring."""
    pg.goto("/pantry")
    yield "pantry"
    pantry_row(pg, "Bread").locator("summary").click()
    expect(pantry_row(pg, "Bread").get_by_role("button", name="Save")).to_be_visible()
    yield "pantry-edit-open"
    pg.goto("/trip")
    yield "trip"
    name_input(pg).fill("e")
    expect(suggestion_buttons(pg).first).to_be_visible()
    yield "trip-autocomplete"
    name_input(pg).fill("")
    expect(suggestion_buttons(pg)).to_have_count(0)
    press_enter_add(pg, "   ")
    expect(alert(pg)).to_be_visible()
    yield "trip-error-toast"


@pytest.mark.parametrize("size", ["phone", "small", "desktop"])
def test_s2_no_horizontal_overflow_and_tap_targets(page, make_page, size):
    setup_mid_trip(page)
    add_item(page, "Extra virtuous olive oil with a long name " + "W" * 40, kind="once")
    w, h = SIZES[size]
    pg = page if size == "phone" else make_page(w, h)
    problems = {}
    for state in _states_to_check(pg):
        assert_no_overflow_at(pg, w, f"{size} {state}")
        small_ = small_targets(pg)
        if small_:
            problems[state] = small_
        if size != "phone" and state in ("pantry", "trip", "trip-autocomplete"):
            shot2(pg, f"{size}-{w}-{state}")
    assert not problems, f"{size}: tap targets under {MIN_TAP}x{MIN_TAP}: {problems}"


@pytest.mark.parametrize("size", ["small", "desktop"])
def test_s2_last_item_clear_of_bar_at_other_sizes(page, make_page, size):
    setup_mid_trip(page)
    for i in range(10):
        add_item(page, f"Extra {i}", kind="once")
    pg = make_page(*SIZES[size])
    pg.goto("/trip")
    _assert_last_things_clear(pg, [("Finish trip", pg.get_by_role("button", name="Finish trip")),
                                   ("last cart item", pg.locator("#page-content ul").last.locator("li").last)],
                              f"trip {size}")
    # Add bar and nav fixed at the bottom at this size too.
    nav = pg.locator("nav").bounding_box()
    form = pg.locator("#add-form").bounding_box()
    assert abs(bottom_of(nav) - SIZES[size][1]) <= 1 and bottom_of(form) <= nav["y"] + 0.5
    shot2(pg, f"{size}-trip-scrolled-bottom")


def test_s2_states_use_text_and_icons(page):
    setup_mid_trip(page)
    page.goto("/pantry")
    on_trip = pantry_row(page, "Milk")
    expect(on_trip).to_contain_text("🛒")
    expect(on_trip).to_contain_text("On trip")
    bought = pantry_row(page, "Eggs")
    expect(bought).to_contain_text("✓")
    expect(bought).to_contain_text("Bought")
    # Suggestion rows describe status in words.
    name_input(page).fill("e")
    expect(suggestion_buttons(page).filter(has_text="Eggs")).to_contain_text("Bought")
    expect(suggestion_buttons(page).filter(has_text="Bread")).to_contain_text("Staple")
    # Kind toggle: the selected option is a real checked radio (dot), not just colour.
    expect(page.get_by_role("radio", name="Staple")).to_be_checked()
    shot2(page, "pantry-statuses-with-suggestions")


# ===========================================================================
# ===========================================================================
# Stage 3: Store picker (geolocation, nearby stores via a FAKE Overpass,
# auto-pick, favorites/recent, manual add, failures, store switching).
# Reuses the Stage 1/2 fixtures/helpers above. Never calls the real Overpass
# API: conftest's autouse fixture blocks it and `fake_overpass` replaces it.
# Screenshots: screenshots/ui3-*.png
# ===========================================================================
# ===========================================================================

import threading  # noqa: E402
from collections import Counter  # noqa: E402

import store_finder  # noqa: E402
from conftest import overpass_shop  # noqa: E402

# Distinctive coordinates, so they are easy to spot in any URL or body.
HOME_LAT, HOME_LON = 40.712345, -74.006789
METERS_PER_DEG_LAT = 111_195.0


def north_of_home(meters):
    return HOME_LAT + meters / METERS_PER_DEG_LAT


def shop_at(osm_num, name, meters, **tags):
    """A fake Overpass shop `meters` due north of my (fake) location."""
    return overpass_shop("node", osm_num, name, north_of_home(meters), HOME_LON, **tags)


# Three stores, deliberately listed out of distance order.
THREE_SHOPS = [
    shop_at(3, "Far Foods", 1500),
    shop_at(1, "Corner Grocer", 350, **{"addr:housenumber": "12", "addr:street": "Main St"}),
    shop_at(2, "Mid Market", 800),
]


@pytest.fixture
def geo_page(browser, live_server):
    """Pages on the same live server with a fake location.

    geo_page(accuracy=..., size="phone"|"small"|"desktop", grant=True)
    grant=False leaves location permission un-granted (= denied).
    """
    contexts = []

    def _make(accuracy=500, size="phone", grant=True, lat=HOME_LAT, lon=HOME_LON):
        w, h = SIZES[size]
        mobile = w < 768
        kwargs = dict(viewport={"width": w, "height": h}, is_mobile=mobile, has_touch=mobile,
                      device_scale_factor=2 if mobile else 1, base_url=live_server,
                      geolocation={"latitude": lat, "longitude": lon, "accuracy": accuracy})
        if grant:
            kwargs["permissions"] = ["geolocation"]
        ctx = browser.new_context(**kwargs)
        contexts.append(ctx)
        pg = ctx.new_page()
        pg.set_default_timeout(10_000)
        return pg

    yield _make
    for ctx in contexts:
        ctx.close()


@pytest.fixture
def slow_overpass(monkeypatch):
    """Fake Overpass that waits until the test calls release()."""
    gate = threading.Event()
    started = threading.Event()

    def install(elements):
        def fake_fetch(latitude, longitude):
            started.set()
            gate.wait(15)
            return elements
        monkeypatch.setattr(store_finder, "fetch_overpass_elements", fake_fetch)
        return gate, started

    yield install
    gate.set()  # never leave a server thread hanging


def shot3(page, name, full_page=False):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"ui3-{name}.png"), full_page=full_page)


def nearby_box(page):
    return page.locator("#nearby")


def nearby_rows(page):
    return page.locator("#nearby li")


def nearby_row(page, name):
    return nearby_rows(page).filter(has_text=name)


def saved_section(page, title):
    """The <ul> that follows the Favorites / Recent heading."""
    return page.locator("#saved-stores h2", has_text=re.compile(rf"^{title}$")).locator(
        "xpath=following-sibling::ul[1]")


def picker_store_names(page):
    """Every store name listed anywhere in the picker, in page order."""
    names = page.locator("#saved-stores li form:first-child button > span:first-child, "
                         "#nearby li button span.block.font-medium")
    return [re.sub(r"\s*✓ Current$", "", n).strip() for n in names.all_inner_texts()]


def wait_nearby_list(page):
    expect(nearby_rows(page).first).to_be_visible()


def start_trip_from_trip_page(page):
    page.goto("/trip")
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    expect(page).to_have_url(re.compile(r"/stores\?locate=1$"))


def choose_nearby(page, name):
    nearby_row(page, name).get_by_role("button").click()
    expect(page).to_have_url(re.compile(r"/trip$"))


def store_header(page):
    return page.locator("#page-content a", has_text="Shopping at")


def find_nearby_button(page):
    return page.get_by_role("button", name="Find stores near me")


def assert_shopping_at(page, name):
    expect(store_header(page)).to_be_visible()
    expect(store_header(page)).to_contain_text(name)
    expect(store_header(page)).to_contain_text("Change")
    expect(page.get_by_role("button", name=re.compile(r"Start trip"))).to_have_count(0)


def pick_stores_in_order(page, names):
    """Visit each nearby store once (oldest first) via the picker."""
    for name in names:
        page.goto("/stores")
        find_nearby_button(page).click()
        wait_nearby_list(page)
        choose_nearby(page, name)


# ---------------------------------------------------------------------------
# Start trip -> picker -> nearby list -> Trip with store
# ---------------------------------------------------------------------------


def test_s3_start_trip_searches_automatically_and_shows_sorted_list(geo_page, fake_overpass):
    calls = fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    page.goto("/trip")
    start = page.get_by_role("button", name=re.compile(r"Start trip"))
    expect(start).to_be_visible()
    expect(start).to_contain_text("📍")
    expect(store_header(page)).to_have_count(0)
    shot3(page, "trip-no-store")
    start.click()
    expect(page).to_have_url(re.compile(r"/stores\?locate=1$"))
    expect(page.get_by_role("heading", name="Choose a store")).to_be_visible()
    # Searches on its own: no need to tap "Find stores near me".
    wait_nearby_list(page)
    assert len(calls) == 1
    assert calls[0] == pytest.approx((HOME_LAT, HOME_LON), abs=1e-6)
    names = nearby_rows(page).locator("span.block.font-medium").all_inner_texts()
    assert names == ["Corner Grocer", "Mid Market", "Far Foods"]
    distances = nearby_rows(page).locator("button > span.shrink-0").all_inner_texts()
    assert distances == ["350 m", "800 m", "1.5 km"]
    expect(nearby_row(page, "Corner Grocer")).to_contain_text("12 Main St")
    expect(nearby_box(page)).to_contain_text("OpenStreetMap")
    # Trip tab is the active one on the picker.
    expect(page.locator("nav a[aria-current=page]")).to_contain_text("Trip")
    assert_no_overflow_at(page, 390, "picker nearby loaded")
    shot3(page, "picker-nearby-loaded")
    choose_nearby(page, "Mid Market")
    assert_shopping_at(page, "Mid Market")
    t = toast(page)
    expect(t).to_be_visible()
    expect(t).to_contain_text("Shopping at Mid Market.")
    expect(t).to_contain_text("✓")
    assert_no_overflow_at(page, 390, "trip with store")
    shot3(page, "trip-with-store-header")


def test_s3_loading_message_visible_while_waiting(geo_page, slow_overpass):
    gate, started = slow_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    start_trip_from_trip_page(page)
    loading = nearby_box(page).get_by_text("Finding stores near you…")
    expect(loading).to_be_visible()
    expect(nearby_box(page)).to_have_attribute("aria-live", "polite")
    assert started.wait(10), "server never asked the (fake) store search"
    # Still waiting on the slow search: the message stays.
    expect(loading).to_be_visible()
    expect(page.locator("#loading-bar")).to_have_class(re.compile(r"htmx-request"))
    shot3(page, "picker-loading")
    gate.set()
    wait_nearby_list(page)
    expect(loading).to_have_count(0)


def test_s3_precise_location_next_to_one_store_auto_picks(geo_page, fake_overpass):
    fake_overpass([shop_at(1, "Right Here Market", 30), shop_at(2, "Other Place", 900)])
    page = geo_page(accuracy=15)
    start_trip_from_trip_page(page)
    # Goes straight back to Trip, no list to tap.
    expect(page).to_have_url(re.compile(r"/trip$"))
    assert_shopping_at(page, "Right Here Market")
    t = toast(page)
    expect(t).to_contain_text("You're at Right Here Market")
    expect(t).to_contain_text("Change")
    shot3(page, "trip-auto-picked")
    # Change -> picker (no automatic search this time).
    store_header(page).click()
    expect(page).to_have_url(re.compile(r"/stores$"))
    expect(page.get_by_role("heading", name="Choose a store")).to_be_visible()
    expect(saved_section(page, "Recent")).to_contain_text("Right Here Market")
    expect(saved_section(page, "Recent")).to_contain_text("✓ Current")


@pytest.mark.parametrize("case", ["fuzzy-location", "two-close-stores", "far-from-nearest"])
def test_s3_unclear_location_shows_list_instead_of_auto_pick(geo_page, fake_overpass, case):
    if case == "fuzzy-location":
        shops, accuracy = [shop_at(1, "Right Here Market", 30), shop_at(2, "Other Place", 900)], 300
    elif case == "two-close-stores":
        shops, accuracy = [shop_at(1, "Store A", 30), shop_at(2, "Store B", 90)], 10
    else:
        shops, accuracy = [shop_at(1, "Down The Road", 400)], 10
    fake_overpass(shops)
    page = geo_page(accuracy=accuracy)
    start_trip_from_trip_page(page)
    wait_nearby_list(page)
    expect(page).to_have_url(re.compile(r"/stores\?locate=1$"))
    expect(nearby_rows(page)).to_have_count(len(shops))
    page.goto("/trip")
    expect(store_header(page)).to_have_count(0)


# ---------------------------------------------------------------------------
# Privacy: my coordinates only ever travel in a POST body
# ---------------------------------------------------------------------------


def test_s3_coordinates_never_in_any_url_only_in_post_body(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    requests_seen = []
    page.on("request", lambda r: requests_seen.append((r.method, r.url, r.post_data or "")))
    start_trip_from_trip_page(page)
    wait_nearby_list(page)
    # Also the manual "Find stores near me" / "Try again" path.
    page.goto("/stores")
    find_nearby_button(page).click()
    wait_nearby_list(page)
    choose_nearby(page, "Corner Grocer")
    lat_s, lon_s = f"{HOME_LAT}", f"{HOME_LON}"
    for method, url, _ in requests_seen:
        for needle in (lat_s, lon_s, "40.7123", "74.0067", "latitude", "longitude", "accuracy"):
            assert needle not in url, f"{method} {url} leaks my location ({needle})"
    nearby_posts = [(m, u, b) for m, u, b in requests_seen if u.endswith("/stores/nearby")]
    assert len(nearby_posts) == 2
    for method, url, body in nearby_posts:
        assert method == "POST"
        assert f"latitude={lat_s}" in body and f"longitude={lon_s}" in body, body
    # Only the nearby search carries my coordinates (the store choice sends the
    # STORE's map position, which is fine to store).
    for method, url, body in requests_seen:
        if not url.endswith("/stores/nearby"):
            assert "accuracy" not in body, f"{url} sent my accuracy"


# ---------------------------------------------------------------------------
# Favorites / Recent / Near you / Add a store
# ---------------------------------------------------------------------------


def test_s3_sections_in_order_and_no_store_twice(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS + [shop_at(4, "Fourth Foods", 1200)])
    page = geo_page(accuracy=500)
    # Visit Corner Grocer and Mid Market (both become Recent), star Corner Grocer.
    pick_stores_in_order(page, ["Corner Grocer", "Mid Market"])
    page.goto("/stores")
    saved_section(page, "Recent").get_by_role("button", name="Add Corner Grocer to favorites").click()
    expect(saved_section(page, "Favorites")).to_contain_text("Corner Grocer")
    find_nearby_button(page).click()
    wait_nearby_list(page)
    headings = page.locator("#page-content h2").all_inner_texts()
    assert [h.strip().lower() for h in headings] == ["favorites", "recent", "near you", "add a store"]
    names = picker_store_names(page)
    assert Counter(names) == Counter({"Corner Grocer": 1, "Mid Market": 1, "Far Foods": 1,
                                      "Fourth Foods": 1}), names
    assert names[:2] == ["Corner Grocer", "Mid Market"]
    shot3(page, "picker-favorites-recent-nearby", full_page=True)


def test_s3_favorite_toggle_updates_in_place_and_keeps_nearby(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    pick_stores_in_order(page, ["Corner Grocer"])
    page.goto("/stores")
    find_nearby_button(page).click()
    wait_nearby_list(page)
    expect(nearby_rows(page)).to_have_count(2)  # Corner Grocer is under Recent
    set_marker(page)
    nearby_el = nearby_box(page).element_handle()
    star = page.get_by_role("button", name="Add Corner Grocer to favorites")
    expect(star).to_have_text("☆")
    expect(star).to_have_attribute("aria-pressed", "false")
    star.click()
    unstar = page.get_by_role("button", name="Remove Corner Grocer from favorites")
    expect(unstar).to_have_text("★")
    expect(unstar).to_have_attribute("aria-pressed", "true")
    expect(saved_section(page, "Favorites")).to_contain_text("Corner Grocer")
    expect(page.locator("#saved-stores h2", has_text=re.compile("^Recent$"))).to_have_count(0)
    expect(page.locator("#saved-stores .toast")).to_contain_text("Added to favorites: Corner Grocer.")
    # Loaded nearby results are still there (same node, no reload).
    assert nearby_el.evaluate("el => el.isConnected")
    expect(nearby_rows(page)).to_have_count(2)
    assert_no_reload(page)
    shot3(page, "picker-favorite-starred")
    unstar.click()
    expect(page.get_by_role("button", name="Add Corner Grocer to favorites")).to_have_text("☆")
    expect(saved_section(page, "Recent")).to_contain_text("Corner Grocer")
    expect(page.locator("#saved-stores .toast")).to_contain_text("Removed from favorites")
    expect(nearby_rows(page)).to_have_count(2)
    assert_no_reload(page)


def test_s3_starring_a_recent_store_never_duplicates_a_loaded_nearby_store(geo_page, fake_overpass):
    """Recent shows the last 5 non-favorite stores. Starring one lets the 6th
    (oldest) store back into Recent. If that store is already in the loaded
    "Near you" list, the in-place refresh must not leave it listed twice."""
    shops = [shop_at(i, f"Shop {i}", 100 * i + 150) for i in range(1, 7)]
    fake_overpass(shops)
    page = geo_page(accuracy=500)
    pick_stores_in_order(page, [f"Shop {i}" for i in range(1, 7)])  # Shop 1 oldest
    page.goto("/stores")
    expect(saved_section(page, "Recent").locator("li")).to_have_count(5)
    find_nearby_button(page).click()
    wait_nearby_list(page)
    expect(nearby_rows(page)).to_have_count(1)  # only Shop 1 (not in Recent)
    page.get_by_role("button", name="Add Shop 6 to favorites").click()
    expect(saved_section(page, "Favorites")).to_contain_text("Shop 6")
    names = picker_store_names(page)
    dupes = [n for n, c in Counter(names).items() if c > 1]
    if dupes:
        shot3(page, "bug-store-listed-twice-after-star", full_page=True)
    assert not dupes, f"store(s) listed twice in the picker: {dupes} (all: {names})"


# ---------------------------------------------------------------------------
# Manual add
# ---------------------------------------------------------------------------


def test_s3_manual_add_and_validation_keeps_typed_values(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    page.goto("/stores")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    # Empty name is blocked by the browser; nothing is sent.
    form.get_by_label("Chain").fill("ShopRite")
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/stores$"))
    assert form.get_by_label("Store name").evaluate("e => !e.validity.valid")
    # Whitespace-only name gets past the browser: server message, values kept.
    form.get_by_label("Store name").fill("   ")
    form.get_by_label("Address").fill("1 Elm Rd")
    old = page.locator("#page-content").element_handle()
    form.get_by_role("button", name="Add and shop here").click()
    page.wait_for_function("el => !el.isConnected", arg=old)
    expect(alert(page)).to_be_visible()
    expect(alert(page)).to_contain_text("⚠️")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    expect(form.get_by_label("Chain")).to_have_value("ShopRite")
    expect(form.get_by_label("Address")).to_have_value("1 Elm Rd")
    shot3(page, "manual-add-validation-error")
    form.get_by_label("Store name").fill("Joe's Corner Shop")
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    assert_shopping_at(page, "Joe's Corner Shop")
    expect(store_header(page)).to_contain_text("1 Elm Rd")
    expect(toast(page)).to_contain_text("Added Joe's Corner Shop")
    # Same name+address again reuses the store (only one in Recent).
    page.goto("/stores")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    form.get_by_label("Store name").fill("joe's corner shop")
    form.get_by_label("Address").fill("1 elm rd")
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    page.goto("/stores")
    expect(saved_section(page, "Recent").locator("li")).to_have_count(1)


# ---------------------------------------------------------------------------
# Failures: denied, Overpass down, no results
# ---------------------------------------------------------------------------


def _manual_form_works(page, name):
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    expect(form.get_by_label("Store name")).to_be_editable()
    form.get_by_label("Store name").fill(name)
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    assert_shopping_at(page, name)


def test_s3_location_denied_friendly_message_try_again_and_manual(geo_page, fake_overpass):
    calls = fake_overpass(THREE_SHOPS)
    page = geo_page(grant=False, accuracy=500)
    start_trip_from_trip_page(page)
    box = nearby_box(page)
    expect(box).to_contain_text("Location is turned off for this app")
    expect(box).to_contain_text("add one below")
    expect(box).to_contain_text("📍")
    expect(page.locator("body")).not_to_contain_text("Traceback")
    retry = box.get_by_role("button", name="Try again")
    expect(retry).to_be_visible()
    assert calls == []
    assert_no_overflow_at(page, 390, "picker denied")
    shot3(page, "picker-denied")
    # Turn location on, then Try again works.
    page.context.grant_permissions(["geolocation"])
    retry.click()
    wait_nearby_list(page)
    expect(nearby_rows(page)).to_have_count(3)
    _manual_form_works(page, "Typed In Store")


def test_s3_overpass_failure_friendly_message_try_again(geo_page, fake_overpass):
    fake_overpass(store_finder.StoreLookupError("The store search isn't available right now."))
    page = geo_page(accuracy=500)
    start_trip_from_trip_page(page)
    box = nearby_box(page)
    expect(box).to_contain_text("The store search isn't available right now.")
    expect(box).to_contain_text("⚠️")
    expect(page.locator("body")).not_to_contain_text("Traceback")
    retry = box.get_by_role("button", name="Try again")
    expect(retry).to_be_visible()
    assert_no_overflow_at(page, 390, "picker overpass failure")
    shot3(page, "picker-overpass-failure")
    # Service comes back: Try again shows the list.
    fake_overpass(THREE_SHOPS)
    retry.click()
    wait_nearby_list(page)
    expect(nearby_rows(page)).to_have_count(3)


def test_s3_overpass_failure_manual_form_still_usable(geo_page, fake_overpass):
    fake_overpass(store_finder.StoreLookupError("The store search took too long."))
    page = geo_page(accuracy=500)
    start_trip_from_trip_page(page)
    expect(nearby_box(page)).to_contain_text("The store search took too long.")
    _manual_form_works(page, "Backup Grocer")


def test_s3_no_results_message_with_saved_and_manual_still_shown(geo_page, fake_overpass):
    page = geo_page(accuracy=500)
    page.goto("/stores")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    form.get_by_label("Store name").fill("My Usual")
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    fake_overpass([])
    page.goto("/stores")
    find_nearby_button(page).click()
    box = nearby_box(page)
    expect(box).to_contain_text("No grocery stores found within 2 km")
    expect(box).to_contain_text("🔍")
    expect(saved_section(page, "Recent")).to_contain_text("My Usual")
    assert_no_overflow_at(page, 390, "picker no results")
    shot3(page, "picker-no-results")
    _manual_form_works(page, "Another Manual")


# ---------------------------------------------------------------------------
# Switching stores mid-trip, back arrow, full Stage 1 -> 3 flow
# ---------------------------------------------------------------------------


def test_s3_switch_store_mid_trip_keeps_list_and_checked_items(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    setup_mid_trip(page)  # Milk + Birthday candles to buy, Eggs bought
    start_trip_from_trip_page(page)
    wait_nearby_list(page)
    choose_nearby(page, "Corner Grocer")
    assert_shopping_at(page, "Corner Grocer")
    check_off(page, "Milk")
    assert_progress(page, 2, 3)
    store_header(page).click()
    expect(page).to_have_url(re.compile(r"/stores$"))
    find_nearby_button(page).click()
    wait_nearby_list(page)
    choose_nearby(page, "Far Foods")
    assert_shopping_at(page, "Far Foods")
    expect(toast(page)).to_contain_text("Shopping at Far Foods.")
    expect(page.get_by_role("button", name="Check off Birthday candles")).to_be_visible()
    cart = page.locator("#page-content ul").last
    expect(cart).to_contain_text("Eggs")
    expect(cart).to_contain_text("Milk")
    assert_progress(page, 2, 3)
    check_off(page, "Birthday candles")
    assert_progress(page, 3, 3)
    shot3(page, "trip-after-switching-store")


def test_s3_back_arrow_returns_to_trip(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    start_trip_from_trip_page(page)
    wait_nearby_list(page)
    back = page.get_by_role("link", name="Back to Trip")
    expect(back).to_have_text("←")
    b = back.bounding_box()
    assert b["width"] >= MIN_TAP and b["height"] >= MIN_TAP, b
    back.click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(page.get_by_role("button", name=re.compile(r"Start trip"))).to_be_visible()


def test_s3_full_flow_stage1_to_stage3(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    page.goto("/pantry")
    add_item(page, "Milk")
    running_low(page, "Milk")
    page.get_by_role("link", name="Trip").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(page.get_by_role("button", name="Check off Milk")).to_be_visible()
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    wait_nearby_list(page)
    choose_nearby(page, "Corner Grocer")
    assert_shopping_at(page, "Corner Grocer")
    check_off(page, "Milk")
    assert_progress(page, 1, 1)
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    # A new trip starts without a store.
    expect(page.get_by_role("button", name=re.compile(r"Start trip"))).to_be_visible()
    page.goto("/pantry")
    expect(pantry_row(page, "Milk")).to_contain_text("Running low")


# ---------------------------------------------------------------------------
# Sizes, overflow, tap targets, text + icon
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", ["phone", "small", "desktop"])
def test_s3_picker_and_trip_overflow_and_tap_targets(geo_page, fake_overpass, size):
    long_name = "Supermercado Internacional de Productos Frescos " + "X" * 30
    fake_overpass(THREE_SHOPS + [shop_at(9, long_name, 600, **{
        "addr:housenumber": "1234", "addr:street": "Extraordinarily Long Boulevard Name",
        "addr:city": "Springfield"})])
    w, _ = SIZES[size]
    page = geo_page(accuracy=500, size=size)
    pick_stores_in_order(page, ["Mid Market", "Corner Grocer"])
    page.goto("/stores")
    page.get_by_role("button", name="Add Mid Market to favorites").click()
    expect(saved_section(page, "Favorites")).to_contain_text("Mid Market")
    find_nearby_button(page).click()
    wait_nearby_list(page)
    problems = {}
    assert_no_overflow_at(page, w, f"{size} picker loaded")
    if small_targets(page):
        problems["picker"] = small_targets(page)
    shot3(page, f"{size}-{w}-picker", full_page=True)
    choose_nearby(page, long_name[:20])
    page.goto("/trip")
    add_item(page, "Bananas", kind="once")
    assert_no_overflow_at(page, w, f"{size} trip with long store")
    if small_targets(page):
        problems["trip"] = small_targets(page)
    h = store_header(page).bounding_box()
    assert h["height"] >= MIN_TAP
    shot3(page, f"{size}-{w}-trip-with-store")
    # Failure state at this size.
    page2 = geo_page(grant=False, size=size)
    page2.goto("/stores?locate=1")
    expect(nearby_box(page2).get_by_role("button", name="Try again")).to_be_visible()
    assert_no_overflow_at(page2, w, f"{size} picker denied")
    if small_targets(page2):
        problems["denied"] = small_targets(page2)
    assert not problems, f"{size}: tap targets under {MIN_TAP}x{MIN_TAP}: {problems}"


def test_s3_states_use_text_and_icons_not_colour_alone(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    pick_stores_in_order(page, ["Corner Grocer", "Mid Market"])
    page.goto("/stores")
    page.get_by_role("button", name="Add Corner Grocer to favorites").click()
    fav = page.get_by_role("button", name="Remove Corner Grocer from favorites")
    not_fav = page.get_by_role("button", name="Add Mid Market to favorites")
    # Filled vs outline star glyph + aria-pressed, not colour only.
    expect(fav).to_have_text("★")
    expect(not_fav).to_have_text("☆")
    # Current store marked with a tick and a word.
    expect(saved_section(page, "Recent").locator("li", has_text="Mid Market")).to_contain_text("✓ Current")
    expect(saved_section(page, "Favorites")).not_to_contain_text("Current")
    for el in (fav, not_fav):
        b = el.bounding_box()
        assert b["width"] >= MIN_TAP and b["height"] >= MIN_TAP, b
    rows = page.locator("#saved-stores li form:first-child button")
    for i in range(rows.count()):
        b = rows.nth(i).bounding_box()
        assert b["height"] >= MIN_TAP, b


# ===========================================================================
# ===========================================================================
# Stage 4: Aisle learning (the "Where is X?" picker after a check-off,
# typed/section/aisle choices, chain guesses, 📍 edit + Forget, grouping
# by aisle/section/category, learned walking order, sizes and tap targets).
# Reuses the Stage 1-3 fixtures/helpers above. Never calls the real Overpass
# API (conftest blocks it; the full-flow test uses `fake_overpass`).
# Screenshots: screenshots/ui4-*.png
# ===========================================================================
# ===========================================================================

import seed as seed_module  # noqa: E402
from conftest import _make_app  # noqa: E402
from models import AisleMapping  # noqa: E402
from models import db as models_db  # noqa: E402


@pytest.fixture
def seeded(live_server, tmp_path):
    """Load seed.py's sample data into the live server's (temporary) DB:
    staples Milk, Eggs, Bread, Bananas, Spinach, Chicken Breast, Rice, Coffee,
    Paper Towels, Toothpaste; FreshWay Maple Ave + Harbor St (numbered aisles)
    and Corner Garden Grocer (sections, seeded walking order)."""
    app = _make_app(tmp_path, csrf_enabled=False)
    with app.app_context():
        seed_module.seed()
        models_db.session.remove()
        models_db.engine.dispose()
    return live_server


@pytest.fixture
def mapping_count(live_server, tmp_path):
    """How many AisleMapping rows exist (read straight from the test DB)."""
    app = _make_app(tmp_path, csrf_enabled=False)

    def _count():
        with app.app_context():
            n = AisleMapping.query.count()
            models_db.session.remove()
            return n

    yield _count
    with app.app_context():
        models_db.engine.dispose()


def shot4(page, name, full_page=False):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"ui4-{name}.png"), full_page=full_page)


def picker(page):
    return page.locator("#aisle-picker")


def picker_card(page):
    """The visible white panel (the <section> itself spans the full width)."""
    return page.locator("#aisle-picker > div")


def picker_title(page):
    return page.locator("#aisle-picker-title")


def grid_button(page, number):
    return picker(page).locator(f"button[aria-label='Aisle {number}']")


def typed_box(page):
    return picker(page).get_by_label("Another aisle or section")


def used_here_chips(page):
    return picker(page).locator("p", has_text=re.compile(r"^Used here before$")).locator(
        "xpath=following-sibling::div[1]").locator("button")


def nav(page):
    return page.get_by_role("navigation", name="Main")


def pin_button(page, name):
    return page.get_by_role("link", name=f"Set aisle for {name}")


def undo(page, name):
    tap_and_wait_swap(page, page.get_by_role("button", name=f"Undo {name}"))


def wait_picker_ready(page):
    """Wait until HTMX has wired up the freshly swapped-in picker forms/links
    (otherwise a very fast tap could submit the plain HTML form instead)."""
    page.wait_for_function("""() => {
      const els = document.querySelectorAll('#aisle-picker form, #aisle-picker a[hx-get]');
      return els.length > 0 && [...els].every(e => e['htmx-internal-data']?.initHash);
    }""")


def check_off_expect_picker(page, name):
    check_off(page, name)
    expect(picker(page)).to_be_visible()
    expect(picker_title(page)).to_have_text(f"Where is {name}?")
    wait_picker_ready(page)


def type_location_and_enter(page, text):
    wait_picker_ready(page)
    typed_box(page).fill(text)
    old = page.locator("#page-content").element_handle()
    typed_box(page).press("Enter")
    page.wait_for_function("el => !el.isConnected", arg=old)


def add_store_manually(page, name, chain="", address=""):
    """Store picker -> "Add a store" form -> lands on Trip shopping there."""
    page.goto("/stores")
    form = page.locator("form", has=page.get_by_role("button", name="Add and shop here"))
    form.get_by_label("Store name").fill(name)
    form.get_by_label("Chain").fill(chain)
    form.get_by_label("Address").fill(address)
    form.get_by_role("button", name="Add and shop here").click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(store_header(page)).to_contain_text(name)


def choose_saved_store(page, name, address=None):
    """Store picker -> tap a store in Favorites/Recent -> Trip."""
    page.goto("/stores")
    button = page.locator("#saved-stores li form:first-child button", has_text=name)
    if address:
        button = button.filter(has_text=address)
    button.first.click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(store_header(page)).to_contain_text(name)
    if address:
        expect(store_header(page)).to_contain_text(address)


def start_trip_at_test_mart(page, items):
    """An independent store (no chain) with `items` added as staples from Trip."""
    add_store_manually(page, "Test Mart", address="1 Test Rd")
    for name in items:
        add_item(page, name)


def mark_low(page, names):
    page.goto("/pantry")
    for name in names:
        running_low(page, name)


GROUPS_JS = r"""
() => [...document.querySelectorAll('#page-content h2.sticky')].map(h => {
  const ul = h.nextElementSibling;
  const names = ul ? [...ul.querySelectorAll('button[id^=check-]')]
      .map(b => b.getAttribute('aria-label').replace(/^Check off /, '')) : [];
  return {header: h.textContent.replace(/\s+/g, ' ').trim(), names};
})
"""


def trip_groups(page):
    """[(label, by_category, [item names])] for the to-buy groups, in page order."""
    out = []
    for g in page.evaluate(GROUPS_JS):
        if g["header"] == "In the cart":
            continue
        parts = [p.strip() for p in g["header"].split("·")]
        out.append((parts[0], "by category" in parts, g["names"]))
    return out


def group_labels(page):
    return [label for label, _, _ in trip_groups(page)]


def group_of(page, name):
    for label, by_cat, names in trip_groups(page):
        if name in names:
            return label, by_cat
    raise AssertionError(f"{name} not in any to-buy group: {trip_groups(page)}")


def small_targets_in(page, root_selector):
    js = TAP_JS.replace("() =>", "(rootSel) =>", 1).replace(
        "document.querySelectorAll(sel)", "document.querySelector(rootSel).querySelectorAll(sel)")
    return [t for t in page.evaluate(js, root_selector) if t["w"] < MIN_TAP or t["h"] < MIN_TAP]


def assert_panel_docked_above_tabs(page, where):
    """The panel sits at the bottom, directly on top of the tabs, never over them."""
    card = picker_card(page).bounding_box()
    tabs = nav(page).bounding_box()
    vh = page.viewport_size["height"]
    assert abs(bottom_of(card) - tabs["y"]) <= 2, f"{where}: panel bottom {bottom_of(card)} vs tabs top {tabs['y']}"
    assert card["y"] >= 0, f"{where}: panel top is off screen: {card}"
    assert bottom_of(tabs) <= vh + 1, f"{where}: tabs pushed off screen {tabs}"
    # The tabs are what is actually painted (and tappable) at their centre.
    hit = page.evaluate(
        "([x, y]) => !!document.elementFromPoint(x, y)?.closest('nav')",
        [tabs["x"] + tabs["width"] / 4, tabs["y"] + tabs["height"] / 2])
    assert hit, f"{where}: tabs are covered by the panel"


def assert_toast_clear_of_panel(page, where):
    t = toast(page).bounding_box()
    c = picker_card(page).bounding_box()
    assert t is not None and c is not None
    assert not overlaps(t, c), f"{where}: toast {t} overlaps panel {c}"


# ---------------------------------------------------------------------------
# The picker appears after a check-off, docked at the bottom
# ---------------------------------------------------------------------------


def test_s4_picker_appears_after_check_off_docked_at_bottom(page):
    start_trip_at_test_mart(page, ["Milk", "Bread", "Spinach"])
    set_marker(page)
    check_off_expect_picker(page, "Bread")
    assert_no_reload(page)
    expect(picker(page)).to_contain_text("At Test Mart")
    expect(picker(page)).to_contain_text("optional")
    # Every kind of choice is there: aisle grid 1-30, sections, text box, Skip.
    expect(picker(page).locator("button[name=aisle_number]")).to_have_count(30)
    expect(grid_button(page, 1)).to_have_text("1")
    expect(grid_button(page, 30)).to_have_text("30")
    # Its own category (Bakery) is the first section chip.
    sections = picker(page).locator("p", has_text=re.compile(r"^Section$")).locator(
        "xpath=following-sibling::div[1]").locator("button")
    expect(sections.first).to_have_text("Bakery")
    expect(typed_box(page)).to_be_visible()
    expect(picker(page).get_by_role("link", name="Skip")).to_be_visible()
    # Docked on the tabs, covering the add bar, tabs still usable.
    assert_panel_docked_above_tabs(page, "phone")
    vh = page.viewport_size["height"]
    card = picker_card(page).bounding_box()
    assert card["y"] >= vh * 0.2, f"panel takes over the whole screen: {card}"
    # The "Got Bread." message is readable and not under the panel.
    expect(toast(page)).to_contain_text("Got Bread.")
    assert_toast_clear_of_panel(page, "after check-off")
    # The row I just tapped (now "In the cart") can be scrolled up above the panel.
    bought = page.locator("#page-content li", has_text="Bread").filter(
        has=page.get_by_role("button", name="Undo Bread"))
    rb = bought.bounding_box()
    page.evaluate(f"window.scrollBy(0, {bottom_of(rb) - card['y'] + 8})")
    page.wait_for_function(
        "([el, top]) => el.getBoundingClientRect().bottom <= top",
        arg=[bought.element_handle(), card["y"]])
    rb = bought.bounding_box()
    assert rb["y"] >= 0 and bottom_of(rb) <= card["y"], rb
    shot4(page, "picker-open-phone")


# ---------------------------------------------------------------------------
# Choosing an aisle: closes, confirms, regroups (numeric, by category last)
# ---------------------------------------------------------------------------


def test_s4_tap_aisle_saves_closes_toasts_and_regroups(page):
    start_trip_at_test_mart(page, ["Spinach", "Bread", "Milk"])
    # Nothing known yet at this store: everything grouped by category.
    assert trip_groups(page) == [("Produce", True, ["Spinach"]), ("Dairy", True, ["Milk"]),
                                 ("Bakery", True, ["Bread"])], trip_groups(page)
    check_off_expect_picker(page, "Spinach")
    tap_and_wait_swap(page, grid_button(page, 10))
    expect(picker(page)).to_have_count(0)
    expect(status(page)).to_contain_text("Saved: Spinach is in Aisle 10 at Test Mart.")
    check_off_expect_picker(page, "Bread")
    tap_and_wait_swap(page, grid_button(page, 2))
    expect(picker(page)).to_have_count(0)
    expect(status(page)).to_contain_text("Saved: Bread is in Aisle 2 at Test Mart.")
    shot4(page, "after-saving-aisle")
    # Back on the list, they are grouped by aisle: 2 before 10, unknowns by category last.
    undo(page, "Spinach")
    undo(page, "Bread")
    assert trip_groups(page) == [("Aisle 2", False, ["Bread"]), ("Aisle 10", False, ["Spinach"]),
                                 ("Dairy", True, ["Milk"])], trip_groups(page)
    # Already known here: checking it off again does not ask.
    check_off(page, "Bread")
    expect(picker(page)).to_have_count(0)
    shot4(page, "numeric-aisles-and-by-category")


def test_s4_skip_or_tapping_elsewhere_saves_nothing_and_asks_again(page, mapping_count):
    start_trip_at_test_mart(page, ["Milk", "Bread"])
    check_off_expect_picker(page, "Milk")
    tap_and_wait_swap(page, picker(page).get_by_role("link", name="Skip"))
    expect(picker(page)).to_have_count(0)
    expect(alert(page)).to_have_count(0)
    assert mapping_count() == 0
    undo(page, "Milk")
    assert group_of(page, "Milk") == ("Dairy", True)
    # Same item, same store: asked again.
    check_off_expect_picker(page, "Milk")
    # Tapping something else on the list just moves on, saving nothing.
    check_off_expect_picker(page, "Bread")
    undo(page, "Milk")
    expect(picker(page)).to_have_count(0)
    assert mapping_count() == 0
    check_off_expect_picker(page, "Milk")


def test_s4_typed_label_enter_saves_it_and_reuses_spelling_and_chips(page):
    start_trip_at_test_mart(page, ["Milk", "Bread", "Rice", "Eggs"])
    check_off_expect_picker(page, "Milk")
    type_location_and_enter(page, "Back corner")
    expect(picker(page)).to_have_count(0)
    # Enter saved the TYPED text, it did not "press" an aisle/section button.
    expect(status(page)).to_contain_text("Saved: Milk is in Back corner at Test Mart.")
    check_off_expect_picker(page, "Bread")
    expect(used_here_chips(page)).to_have_text(["Back corner"])
    typed_box(page).fill("BACK CORNER")
    tap_and_wait_swap(page, picker(page).get_by_role("button", name="Save", exact=True))
    expect(status(page)).to_contain_text("Saved: Bread is in Back corner at Test Mart.")
    check_off_expect_picker(page, "Rice")
    type_location_and_enter(page, "aisle 42")
    expect(status(page)).to_contain_text("Saved: Rice is in Aisle 42 at Test Mart.")
    # Places used here before are offered as one-tap chips.
    check_off_expect_picker(page, "Eggs")
    expect(used_here_chips(page)).to_have_text(["Back corner", "Aisle 42"])
    shot4(page, "picker-used-here-chips")
    tap_and_wait_swap(page, used_here_chips(page).filter(has_text="Back corner"))
    expect(status(page)).to_contain_text("Saved: Eggs is in Back corner at Test Mart.")
    for name in ["Milk", "Bread", "Rice", "Eggs"]:
        undo(page, name)
    groups = [(label, by_cat, sorted(names)) for label, by_cat, names in trip_groups(page)]
    assert groups == [("Aisle 42", False, ["Rice"]),
                      ("Back corner", False, ["Bread", "Eggs", "Milk"])], groups


@pytest.mark.parametrize("typed, message", [
    ("aisle 0", "Aisle numbers go from 1 to 200."),
    ("201", "Aisle numbers go from 1 to 200."),
    ("   ", "Please choose an aisle or a section."),
])
def test_s4_invalid_typed_input_keeps_panel_and_text(page, mapping_count, typed, message):
    start_trip_at_test_mart(page, ["Milk"])
    check_off_expect_picker(page, "Milk")
    type_location_and_enter(page, typed)
    expect(alert(page)).to_contain_text(message)
    expect(picker(page)).to_be_visible()
    expect(picker_title(page)).to_have_text("Where is Milk?")
    expect(typed_box(page)).to_have_value(typed)
    assert mapping_count() == 0
    assert_toast_clear_of_panel(page, f"error for {typed!r}")
    assert_panel_docked_above_tabs(page, f"error for {typed!r}")
    if typed == "aisle 0":
        shot4(page, "picker-invalid-input")
    # Fixing it works from the same panel.
    type_location_and_enter(page, "aisle 5")
    expect(status(page)).to_contain_text("Saved: Milk is in Aisle 5 at Test Mart.")


@pytest.mark.parametrize("typed", ["12345", "aisle 12345"])
def test_s4_typed_junk_aisle_number_is_rejected_not_saved_as_section(page, mapping_count, typed):
    """Spec: junk numbers -> friendly error, picker stays open, nothing saved."""
    start_trip_at_test_mart(page, ["Milk"])
    check_off_expect_picker(page, "Milk")
    type_location_and_enter(page, typed)
    saved = status(page).all_inner_texts()
    assert mapping_count() == 0, f"{typed!r} was saved as a location: {saved}"
    expect(alert(page)).to_be_visible()
    expect(picker(page)).to_be_visible()
    expect(typed_box(page)).to_have_value(typed)


# ---------------------------------------------------------------------------
# Chain guesses, section stores, switching stores
# ---------------------------------------------------------------------------


def test_s4_chain_guess_rows_and_one_tap_confirm(seeded, page):
    mark_low(page, ["Milk", "Toothpaste", "Spinach"])
    add_store_manually(page, "FreshWay Market", chain="FreshWay", address="9 Oak Rd")
    groups = trip_groups(page)
    # Milk and Toothpaste are known at the other FreshWay stores: estimated.
    milk_group, milk_by_cat = group_of(page, "Milk")
    assert milk_group in ("Aisle 2", "Aisle 12") and not milk_by_cat, groups
    assert group_of(page, "Toothpaste")[0] in ("Aisle 10", "Aisle 14"), groups
    assert group_of(page, "Spinach") == ("Produce", True), groups
    assert group_labels(page)[-1] == "Produce", groups
    for name in ["Milk", "Toothpaste"]:
        row = page.get_by_role("button", name=f"Check off {name}")
        expect(row).to_contain_text("≈ Guess from other FreshWay")
    expect(page.get_by_role("button", name="Check off Spinach")).not_to_contain_text("Guess")
    shot4(page, "trip-chain-guesses")
    # The picker offers the guess as a one-tap confirm button.
    check_off_expect_picker(page, "Milk")
    expect(picker(page)).to_contain_text("Guess from other FreshWay")
    confirm = picker(page).get_by_role("button", name=re.compile(r"yes, that's right"))
    expect(confirm).to_have_text(f"≈ {milk_group} — yes, that's right")
    b = confirm.bounding_box()
    assert b["height"] >= MIN_TAP, b
    shot4(page, "picker-chain-guess")
    tap_and_wait_swap(page, confirm)
    expect(status(page)).to_contain_text(f"Saved: Milk is in {milk_group} at FreshWay Market.")
    undo(page, "Milk")
    # Now confirmed here: same group, no "≈ Guess" label any more.
    assert group_of(page, "Milk") == (milk_group, False)
    expect(page.get_by_role("button", name="Check off Milk")).not_to_contain_text("Guess")
    check_off(page, "Milk")
    expect(picker(page)).to_have_count(0)


def test_s4_section_store_grouping_and_switching_stores(seeded, page):
    mark_low(page, ["Bananas", "Milk", "Bread", "Rice", "Coffee", "Toothpaste"])
    choose_saved_store(page, "Corner Garden Grocer")
    # Sections in the seeded walking order, then unknown items by category (CATEGORIES order).
    assert trip_groups(page) == [
        ("Front", False, ["Bananas"]), ("Back wall", False, ["Milk"]),
        ("Checkout area", False, ["Bread"]), ("Pantry", True, ["Rice"]),
        ("Drinks", True, ["Coffee"]), ("Personal Care", True, ["Toothpaste"]),
    ], trip_groups(page)
    expect(page.locator("#page-content h2", has_text="Pantry")).to_contain_text("by category")
    shot4(page, "trip-section-store")
    # Sections used here are offered as chips, in walking order.
    check_off_expect_picker(page, "Rice")
    expect(used_here_chips(page)).to_have_text(["Front", "Back wall", "Checkout area"])
    tap_and_wait_swap(page, used_here_chips(page).filter(has_text="Back wall"))
    expect(status(page)).to_contain_text("Saved: Rice is in Back wall at Corner Garden Grocer.")
    undo(page, "Rice")
    assert group_of(page, "Rice") == ("Back wall", False)
    # Switching stores changes the grouping (numeric aisle order: 3, 7, 8, 12, 14).
    choose_saved_store(page, "FreshWay Market", "Maple Ave")
    assert trip_groups(page) == [
        ("Aisle 3", False, ["Bread"]), ("Aisle 7", False, ["Rice"]), ("Aisle 8", False, ["Coffee"]),
        ("Aisle 12", False, ["Milk"]), ("Aisle 14", False, ["Toothpaste"]),
        ("Produce", True, ["Bananas"]),
    ], trip_groups(page)
    shot4(page, "trip-numbered-aisles-maple")
    choose_saved_store(page, "FreshWay Market", "Harbor St")
    assert group_labels(page) == ["Aisle 2", "Aisle 5", "Aisle 6", "Aisle 9", "Aisle 10", "Produce"]
    assert group_of(page, "Milk") == ("Aisle 2", False)
    assert group_of(page, "Toothpaste") == ("Aisle 10", False)
    # Corner Garden was not touched by the FreshWay mappings.
    choose_saved_store(page, "Corner Garden Grocer")
    assert group_of(page, "Milk") == ("Back wall", False)


# ---------------------------------------------------------------------------
# 📍 edit and Forget
# ---------------------------------------------------------------------------


def test_s4_pin_opens_picker_on_to_buy_and_bought_rows_and_forget(seeded, page):
    mark_low(page, ["Milk", "Bread"])
    choose_saved_store(page, "FreshWay Market", "Maple Ave")
    expect(pin_button(page, "Milk")).to_be_visible()
    tap_and_wait_swap(page, pin_button(page, "Milk"))
    wait_picker_ready(page)
    expect(picker_title(page)).to_have_text("Where is Milk?")
    expect(picker(page)).to_contain_text("✓ Saved: Aisle 12")
    forget = picker(page).get_by_role("button", name="Forget")
    b = forget.bounding_box()
    assert b["width"] >= MIN_TAP and b["height"] >= MIN_TAP, b
    shot4(page, "pin-edit-with-forget")
    tap_and_wait_swap(page, forget)
    expect(picker(page)).to_have_count(0)
    expect(status(page)).to_contain_text("Forgot where Milk is at FreshWay Market.")
    # Falls back to the other FreshWay's aisle, clearly labelled as a guess.
    assert group_of(page, "Milk") == ("Aisle 2", False)
    expect(page.get_by_role("button", name="Check off Milk")).to_contain_text("≈ Guess from other FreshWay")
    # Bought rows get 📍 too (Bread is known here, so no automatic picker).
    check_off(page, "Bread")
    expect(picker(page)).to_have_count(0)
    expect(pin_button(page, "Bread")).to_be_visible()
    # After switching store, a bought item's location still belongs to Maple Ave.
    choose_saved_store(page, "FreshWay Market", "Harbor St")
    tap_and_wait_swap(page, pin_button(page, "Bread"))
    wait_picker_ready(page)
    expect(picker(page)).to_contain_text("✓ Saved: Aisle 3")
    tap_and_wait_swap(page, grid_button(page, 4))
    expect(status(page)).to_contain_text("Saved: Bread is in Aisle 4 at FreshWay Market.")
    undo(page, "Bread")
    assert group_of(page, "Bread") == ("Aisle 9", False)  # Harbor St unchanged
    choose_saved_store(page, "FreshWay Market", "Maple Ave")
    assert group_of(page, "Bread") == ("Aisle 4", False)


def test_s4_no_picker_and_no_pin_without_a_store(page):
    page.goto("/pantry")
    add_item(page, "Milk")
    add_item(page, "Bread")
    running_low(page, "Milk")
    running_low(page, "Bread")
    page.goto("/trip")
    expect(page.get_by_role("button", name=re.compile(r"Start trip"))).to_be_visible()
    expect(page.get_by_role("link", name=re.compile(r"^Set aisle for"))).to_have_count(0)
    check_off(page, "Milk")
    expect(status(page)).to_contain_text("Got Milk.")
    expect(picker(page)).to_have_count(0)
    expect(page.get_by_role("link", name=re.compile(r"^Set aisle for"))).to_have_count(0)
    # Grouping is by category as before (no "by category" store wording needed).
    assert group_labels(page) == ["Bakery"]


# ---------------------------------------------------------------------------
# Learned walking order
# ---------------------------------------------------------------------------


def test_s4_learned_walking_order_reorders_sections_after_finishing(page):
    page.goto("/pantry")
    add_item(page, "Soap")
    add_item(page, "Apples")
    add_store_manually(page, "Test Mart", address="1 Test Rd")
    mark_low(page, ["Soap", "Apples"])
    page.goto("/trip")
    check_off_expect_picker(page, "Soap")
    type_location_and_enter(page, "Zebra end")
    check_off_expect_picker(page, "Apples")
    type_location_and_enter(page, "Apple end")
    # Unlearned labels: alphabetical.
    undo(page, "Soap")
    undo(page, "Apples")
    assert group_labels(page) == ["Apple end", "Zebra end"]
    # Walk it the other way round, then finish.
    check_off(page, "Soap")
    check_off(page, "Apples")
    expect(picker(page)).to_have_count(0)
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    mark_low(page, ["Soap", "Apples"])
    choose_saved_store(page, "Test Mart")
    assert group_labels(page) == ["Zebra end", "Apple end"], trip_groups(page)
    shot4(page, "learned-walking-order")


# ---------------------------------------------------------------------------
# The complete workflow (Stage 1 -> 4)
# ---------------------------------------------------------------------------


def test_s4_complete_workflow_staple_to_next_trip_grouping(geo_page, fake_overpass):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    page.goto("/pantry")
    add_item(page, "Oat Milk")
    add_item(page, "Bread")
    running_low(page, "Oat Milk")
    running_low(page, "Bread")
    page.get_by_role("link", name="Trip").click()
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    wait_nearby_list(page)
    choose_nearby(page, "Corner Grocer")
    assert_shopping_at(page, "Corner Grocer")
    check_off_expect_picker(page, "Oat Milk")
    tap_and_wait_swap(page, grid_button(page, 4))
    expect(status(page)).to_contain_text("Saved: Oat Milk is in Aisle 4 at Corner Grocer.")
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(status(page)).to_be_visible()
    # Pantry: Oat Milk bought, Bread carried over.
    page.get_by_role("link", name="Pantry").click()
    expect(pantry_row(page, "Oat Milk").get_by_role("button", name="Running low")).to_be_visible()
    expect(pantry_row(page, "Bread")).to_contain_text("On trip")
    running_low(page, "Oat Milk")
    # Next trip at the same store (now listed under Recent in the picker):
    # Oat Milk is in Aisle 4, Bread still by category.
    page.get_by_role("link", name="Trip").click()
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    wait_nearby_list(page)
    saved_section(page, "Recent").get_by_role("button", name=re.compile(r"^Corner Grocer")).click()
    expect(page).to_have_url(re.compile(r"/trip$"))
    assert_shopping_at(page, "Corner Grocer")
    assert trip_groups(page) == [("Aisle 4", False, ["Oat Milk"]), ("Bakery", True, ["Bread"])], \
        trip_groups(page)
    check_off(page, "Oat Milk")
    expect(picker(page)).to_have_count(0)
    shot4(page, "full-flow-next-trip")


# ---------------------------------------------------------------------------
# Sizes: overflow, tap targets, scrolling panel, tabs, toast, list behind it
# ---------------------------------------------------------------------------


def _open_both_picker_kinds(page):
    """Yields after opening (1) a check-off picker with a chain guess and chips,
    then (2) a 📍 picker with a saved location and Forget."""
    mark_low(page, ["Milk", "Spinach", "Bread"])
    add_store_manually(page, "FreshWay Market", chain="FreshWay", address="9 Oak Rd")
    # One confirmed aisle + section here, so "Used here before" chips show.
    check_off_expect_picker(page, "Spinach")
    type_location_and_enter(page, "Fresh produce wall")
    check_off_expect_picker(page, "Bread")
    tap_and_wait_swap(page, grid_button(page, 7))
    check_off_expect_picker(page, "Milk")
    yield "guess"
    tap_and_wait_swap(page, picker(page).get_by_role("link", name="Skip"))
    tap_and_wait_swap(page, pin_button(page, "Bread"))
    wait_picker_ready(page)
    expect(picker(page)).to_contain_text("✓ Saved: Aisle 7")
    yield "forget"


@pytest.mark.parametrize("size", ["phone", "small", "desktop"])
def test_s4_picker_sizes_overflow_tap_targets_tabs_toast(seeded, make_page, size):
    w, h = SIZES[size]
    page = make_page(w, h)
    problems = {}
    for state in _open_both_picker_kinds(page):
        where = f"{size} {state}"
        expect(picker(page)).to_be_visible()
        assert_no_overflow_at(page, w, where)
        small = small_targets_in(page, "#aisle-picker")
        small += [t for t in small_targets_in(page, "#page-content") if "Set aisle" in t["name"]]
        if small:
            problems[state] = small
        assert_panel_docked_above_tabs(page, where)
        if state == "guess":
            expect(used_here_chips(page)).to_have_text(["Fresh produce wall", "Aisle 7"])
            assert_toast_clear_of_panel(page, where)
            # The panel's own list scrolls when it's taller than the room it has,
            # and the text box + Save can be reached above the tabs.
            scroller = picker(page).locator(".overflow-y-auto")
            assert scroller.evaluate("e => getComputedStyle(e).overflowY") == "auto"
            save = picker(page).get_by_role("button", name="Save", exact=True)
            save.scroll_into_view_if_needed()
            sb, tb = save.bounding_box(), nav(page).bounding_box()
            cb = picker_card(page).bounding_box()
            assert cb["y"] <= sb["y"] and bottom_of(sb) <= tb["y"], (sb, cb, tb)
            # Header (title + Skip) stays visible while the panel's list scrolls.
            assert picker_title(page).bounding_box()["y"] >= cb["y"] - 1
            scroller.evaluate("e => e.scrollTop = 0")
            shot4(page, f"picker-open-{size}-{w}")
        else:
            shot4(page, f"pin-forget-{size}-{w}")
    assert not problems, f"{size}: picker tap targets under {MIN_TAP}x{MIN_TAP}: {problems}"


@pytest.mark.parametrize("size", ["phone", "small"])
def test_s4_list_still_reachable_above_open_panel(make_page, size):
    """The list behind the panel still works: scrolled to the end, the
    Finish trip button can be brought fully above the panel."""
    w, h = SIZES[size]
    page = make_page(w, h)
    start_trip_at_test_mart(page, ["Milk", "Bread", "Rice", "Eggs", "Apples"])
    check_off_expect_picker(page, "Milk")
    scroll_to_end(page)
    finish = page.get_by_role("button", name="Finish trip")
    fb, cb = finish.bounding_box(), picker_card(page).bounding_box()
    if bottom_of(fb) > cb["y"]:
        shot4(page, f"problem-finish-hidden-under-panel-{size}-{w}")
    assert bottom_of(fb) <= cb["y"], f"{size}: Finish trip {fb} stays under the panel {cb}"


def test_s4_long_item_name_in_picker_wraps_at_320(make_page):
    page = make_page(320, 568)
    name = "Extra creamy organic unsweetened oat milk barista edition " + "X" * 30
    start_trip_at_test_mart(page, [name])
    check_off(page, name)
    expect(picker(page)).to_be_visible()
    assert_no_overflow_at(page, 320, "picker long name")
    skip = picker(page).get_by_role("link", name="Skip")
    sb = skip.bounding_box()
    assert sb["x"] + sb["width"] <= 320 and sb["width"] >= MIN_TAP, sb
    assert_panel_docked_above_tabs(page, "long name 320")
    shot4(page, "picker-long-name-320")
    # The "Got ..." message must not be hidden behind (or drawn over) the panel.
    expect(toast(page)).to_contain_text("Got Extra creamy")
    assert_toast_clear_of_panel(page, "long name 320")


def test_s4_sticky_aisle_headers_while_scrolling(seeded, page):
    mark_low(page, ["Milk", "Eggs", "Bread", "Bananas", "Spinach", "Chicken Breast", "Rice",
                    "Coffee", "Paper Towels", "Toothpaste"])
    choose_saved_store(page, "FreshWay Market", "Maple Ave")
    assert group_labels(page) == ["Aisle 3", "Aisle 7", "Aisle 8", "Aisle 12", "Aisle 14",
                                  "Aisle 15", "Produce", "Meat"]
    header = page.locator("#page-content h2", has_text=re.compile(r"^\s*Aisle 12\b"))
    lst = header.locator("xpath=following-sibling::ul[1]")
    top = page.evaluate("el => el.getBoundingClientRect().top + window.scrollY", lst.element_handle())
    page.evaluate(f"window.scrollTo(0, {top} + 30)")
    page.wait_for_function(f"() => Math.abs(window.scrollY - ({top} + 30)) < 2")
    hb = header.bounding_box()
    assert abs(hb["y"]) <= 1, f"Aisle 12 header not stuck at top: {hb}"
    on_top = page.evaluate(
        "([x, y]) => document.elementFromPoint(x, y).closest('h2')?.textContent || ''",
        [hb["x"] + 20, hb["y"] + hb["height"] / 2])
    assert "Aisle 12" in on_top, on_top
    shot4(page, "sticky-aisle-header")


def test_s4_states_use_text_and_icons_not_colour_alone(seeded, page):
    mark_low(page, ["Milk", "Spinach"])
    add_store_manually(page, "FreshWay Market", chain="FreshWay", address="9 Oak Rd")
    # Estimated: ≈ + words; unknown: "by category" in the header.
    expect(page.get_by_role("button", name="Check off Milk")).to_contain_text("≈ Guess from other FreshWay")
    expect(page.locator("#page-content h2", has_text="Produce")).to_contain_text("by category")
    # 📍 is icon-only but has a spoken name; the emoji itself is hidden from screen readers.
    pin = pin_button(page, "Milk")
    expect(pin.locator("[aria-hidden=true]")).to_have_text("📍")
    # The saved state says so in words with a tick.
    check_off_expect_picker(page, "Milk")
    tap_and_wait_swap(page, grid_button(page, 3))
    tap_and_wait_swap(page, pin_button(page, "Milk"))
    wait_picker_ready(page)
    expect(picker(page)).to_contain_text("✓ Saved: Aisle 3")
    expect(picker(page).get_by_role("button", name="Forget")).to_have_text("Forget")
    # The panel is a labelled region, so screen readers announce what it's for.
    expect(page.get_by_role("region", name="Where is Milk?")).to_be_visible()


# ===== STAGE 5 UI TESTS =====
# Smart nudges ("Probably running low?"), login/logout, the complete
# workflow (Stage 1 -> 5) and a re-check of every screen at 390x844,
# 320x568 and desktop. Reuses the fixtures/helpers above. Purchase history
# is written straight into the live server's temporary DB with controlled
# dates. Never calls the real Overpass API. Screenshots: screenshots/ui5-*.png

from datetime import timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from werkzeug.serving import make_server  # noqa: E402

from app import create_app  # noqa: E402
from models import Item, PurchaseHistory, Store, Trip, TripItem, utc_now  # noqa: E402

S5_PASSWORD = "test-only-password-123"


def shot5(page, name, full_page=False):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, f"ui5-{name}.png"), full_page=full_page)


@pytest.fixture
def s5_db(live_server, tmp_path):
    """Run a function inside an app context on the live server's temp DB."""
    app = _make_app(tmp_path, csrf_enabled=False)

    def run(fn):
        with app.app_context():
            try:
                return fn()
            finally:
                models_db.session.remove()

    yield run
    with app.app_context():
        models_db.engine.dispose()


def add_history(s5_db, history, staple=True):
    """history = {name: [days_ago, ...]}. Creates missing items (as staples
    unless staple=False) and adds one purchase per entry."""
    def _do():
        now = utc_now()
        for name, days in history.items():
            item = Item.query.filter_by(normalized_name=name.casefold()).first()
            if item is None:
                item = Item(display_name=name, normalized_name=name.casefold(), is_staple=staple)
                models_db.session.add(item)
                models_db.session.flush()
            for d in days:
                models_db.session.add(PurchaseHistory(item_id=item.id,
                                                      purchased_at=now - timedelta(days=d)))
        models_db.session.commit()
    s5_db(_do)


def nudge_box(page):
    return page.locator("section[aria-labelledby=restock-title]")


def nudge_rows(page):
    return nudge_box(page).locator("li")


def nudge_names(page):
    return [n.strip() for n in nudge_box(page).locator("li p.font-medium").all_inner_texts()]


def nudge_detail(page, name):
    row = nudge_rows(page).filter(has=page.locator("p.font-medium", has_text=re.compile(rf"^{re.escape(name)}$")))
    return re.sub(r"\s+", " ", row.locator("p.text-sm").inner_text()).strip()


def trip_item_count(s5_db, name):
    def _do():
        item = Item.query.filter_by(normalized_name=name.casefold()).one()
        return TripItem.query.join(Trip).filter(Trip.status == "active",
                                                TripItem.item_id == item.id).count()
    return s5_db(_do)


SAFE_BOTTOM_PX = 34  # iPhone home-indicator inset


def assert_safe_bottom(page, where):
    """viewport-fit=cover is set, and with a simulated 34px bottom inset the
    fixed bottom stack pads itself above the home indicator."""
    meta = page.locator("meta[name=viewport]").get_attribute("content")
    assert "viewport-fit=cover" in meta, meta
    stack = page.locator("div.safe-bottom")
    if stack.count() == 0:
        return  # page without the bottom stack (login)
    page.evaluate(f"document.documentElement.style.setProperty('--safe-bottom', '{SAFE_BOTTOM_PX}px')")
    try:
        pad = stack.evaluate("e => parseFloat(getComputedStyle(e).paddingBottom)")
        assert abs(pad - SAFE_BOTTOM_PX) < 0.5, f"{where}: bottom stack padding {pad}"
        tabs = nav(page).bounding_box()
        vh = page.viewport_size["height"]
        assert bottom_of(tabs) <= vh - SAFE_BOTTOM_PX + 1, f"{where}: tabs {tabs} in the home-indicator area"
    finally:
        page.evaluate("document.documentElement.style.removeProperty('--safe-bottom')")


# ---------------------------------------------------------------------------
# Password-protected live server (APP_PASSWORD set)
# ---------------------------------------------------------------------------


@pytest.fixture
def pw_server(tmp_path):
    database_file = tmp_path / "login.db"
    flask_app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-key",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_file}",
        "WTF_CSRF_ENABLED": True,
        "APP_PASSWORD": S5_PASSWORD,
    })
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def run(fn):
        with flask_app.app_context():
            try:
                return fn()
            finally:
                models_db.session.remove()

    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", db=run)
    finally:
        server.shutdown()
        with flask_app.app_context():
            models_db.engine.dispose()


@pytest.fixture
def pw_page(browser, pw_server):
    contexts = []

    def _make(size="phone"):
        w, h = SIZES[size]
        mobile = w < 768
        ctx = browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                  has_touch=mobile, device_scale_factor=2 if mobile else 1,
                                  base_url=pw_server.url)
        contexts.append(ctx)
        pg = ctx.new_page()
        pg.set_default_timeout(10_000)
        return pg

    yield _make
    for ctx in contexts:
        ctx.close()


def password_box(page):
    return page.get_by_label("Password")


def log_in(page, password=S5_PASSWORD):
    password_box(page).fill(password)
    page.get_by_role("button", name="Log in").click()


# ---------------------------------------------------------------------------
# 1. The complete workflow (spec "Final integration workflow"), 390x844
# ---------------------------------------------------------------------------


def test_s5_complete_workflow_add_to_finish_and_history(geo_page, fake_overpass, s5_db):
    fake_overpass(THREE_SHOPS)
    page = geo_page(accuracy=500)
    # 1. Add staple
    page.goto("/pantry")
    add_item(page, "Oat Milk")
    expect(pantry_row(page, "Oat Milk").get_by_role("button", name="Running low")).to_be_visible()
    shot5(page, "flow-01-staple-added")
    # 2. Mark running low
    running_low(page, "Oat Milk")
    expect(pantry_row(page, "Oat Milk")).to_contain_text("On trip")
    shot5(page, "flow-02-running-low")
    # 3. Start trip
    page.get_by_role("link", name="Trip", exact=True).click()
    expect(page.get_by_role("button", name="Check off Oat Milk")).to_be_visible()
    shot5(page, "flow-03-trip-before-start")
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    expect(page).to_have_url(re.compile(r"/stores\?locate=1$"))
    # 4. Select store (mocked location + fake Overpass)
    wait_nearby_list(page)
    shot5(page, "flow-04-store-picker")
    choose_nearby(page, "Corner Grocer")
    assert_shopping_at(page, "Corner Grocer")
    shot5(page, "flow-05-shopping-at-store")
    # 5. Check off item -> 6. Assign aisle
    check_off_expect_picker(page, "Oat Milk")
    shot5(page, "flow-06-aisle-picker")
    tap_and_wait_swap(page, grid_button(page, 4))
    expect(status(page)).to_contain_text("Saved: Oat Milk is in Aisle 4 at Corner Grocer.")
    expect(picker(page)).to_have_count(0)
    shot5(page, "flow-07-aisle-saved")
    # 7. Finish trip
    tap_and_wait_swap(page, page.get_by_role("button", name="Finish trip"))
    expect(status(page)).to_contain_text("Trip finished. You bought 1 item.")
    expect(page.get_by_text("Your trip is empty.")).to_be_visible()
    shot5(page, "flow-08-trip-finished")
    # 8. Pantry: back to "Running low", no nudge (only one purchase day).
    page.get_by_role("link", name="Pantry", exact=True).click()
    row = pantry_row(page, "Oat Milk")
    expect(row.get_by_role("button", name="Running low")).to_be_visible()
    expect(row).not_to_contain_text("On trip")
    expect(row).not_to_contain_text("Bought")
    expect(nudge_box(page)).to_have_count(0)
    shot5(page, "flow-09-pantry-after")

    # Purchase history in the DB.
    def _history():
        item = Item.query.filter_by(normalized_name="oat milk").one()
        purchases = PurchaseHistory.query.filter_by(item_id=item.id).all()
        trips = Trip.query.all()
        mapping = AisleMapping.query.filter_by(item_id=item.id).one()
        return dict(
            n=len(purchases),
            store=purchases[0].store.name if purchases and purchases[0].store else None,
            age=(utc_now() - purchases[0].purchased_at).total_seconds() if purchases else None,
            linked=purchases[0].trip_item_id is not None if purchases else None,
            trips=[(t.status, t.completed_at is not None, t.store.name if t.store else None) for t in trips],
            aisle=(mapping.aisle_number, Store.query.get(mapping.store_id).name),
            staple=item.is_staple,
        )
    h = s5_db(_history)
    assert h["n"] == 1, h
    assert h["store"] == "Corner Grocer", h
    assert 0 <= h["age"] < 600, h
    assert h["linked"] is True, h
    assert h["trips"] == [("completed", True, "Corner Grocer")], h
    assert h["aisle"] == (4, "Corner Grocer"), h
    assert h["staple"] is True, h

    # An older purchase 10 days ago: usual gap 10 days, bought today -> still no nudge.
    add_history(s5_db, {"Oat Milk": [10]})
    page.reload()
    expect(nudge_box(page)).to_have_count(0)


# ---------------------------------------------------------------------------
# 2. Smart nudges
# ---------------------------------------------------------------------------

NUDGE_HISTORY = {
    "Coffee": [30, 20],        # every 10, last 20 -> 2.0x overdue (first)
    "Milk": [14, 7],           # every 7, last 7 -> due (1.0x)
    "Tea": [2, 1],             # every 1 day, last 1 day -> due, singular wording
    "Apple juice": [6, 3],     # every 3, last 3 -> due (1.0x, sorts before Milk)
    "Eggs": [20, 20],          # one purchase DAY only -> no nudge
    "Rice": [15, 5],           # every 10, last 5 -> not due
    "Yogurt": [7, -3],         # purchase "in the future" -> not due, no crash
    "Bread": [14, 7],          # due, but put on the trip -> no nudge
}
NUDGE_EXPECTED = ["Coffee", "Apple juice", "Milk", "Tea"]


def setup_nudges(page, s5_db):
    page.goto("/pantry")
    for name in NUDGE_HISTORY:
        add_item(page, name)
    expect(nudge_box(page)).to_have_count(0)  # no history yet -> hidden
    running_low(page, "Bread")
    add_history(s5_db, NUDGE_HISTORY)
    add_history(s5_db, {"Candles": [14, 7]}, staple=False)  # one-off: never
    page.reload()
    expect(nudge_box(page)).to_be_visible()


def test_s5_nudges_wording_numbers_order_and_exclusions(page, s5_db):
    setup_nudges(page, s5_db)
    expect(nudge_box(page).get_by_role("heading", name="Probably running low?")).to_be_visible()
    expect(nudge_box(page)).to_contain_text("Based on how often you usually buy these.")
    assert nudge_names(page) == NUDGE_EXPECTED, nudge_names(page)
    assert nudge_detail(page, "Coffee") == "Usually every 10 days · last bought 20 days ago"
    assert nudge_detail(page, "Milk") == "Usually every 7 days · last bought 7 days ago"
    assert nudge_detail(page, "Apple juice") == "Usually every 3 days · last bought 3 days ago"
    assert nudge_detail(page, "Tea") == "Usually every 1 day · last bought 1 day ago"
    for name in NUDGE_EXPECTED:
        btn = nudge_box(page).get_by_role("button", name=f"Add {name} to trip")
        expect(btn).to_be_visible()
        b = btn.bounding_box()
        assert b["width"] >= MIN_TAP and b["height"] >= MIN_TAP, (name, b)
    # The nudge sits at the top of Pantry, above the staples list.
    assert nudge_box(page).bounding_box()["y"] < page.locator("#page-content > ul").bounding_box()["y"]
    assert_no_overflow(page, "pantry with nudges")
    shot5(page, "pantry-nudges-390")
    shot5(page, "pantry-nudges-390-full", full_page=True)


def test_s5_nudge_one_tap_adds_to_trip_then_section_hides(page, s5_db):
    setup_nudges(page, s5_db)
    set_marker(page)
    tap_and_wait_swap(page, nudge_box(page).get_by_role("button", name="Add Coffee to trip"))
    expect(status(page)).to_contain_text("Added Coffee to your trip.")
    assert "Coffee" not in nudge_names(page)
    expect(pantry_row(page, "Coffee")).to_contain_text("On trip")
    assert_no_reload(page)
    shot5(page, "nudge-after-add")
    # Double tap must not duplicate anything.
    old = page.locator("#page-content").element_handle()
    nudge_box(page).get_by_role("button", name="Add Milk to trip").dblclick()
    page.wait_for_function("el => !el.isConnected", arg=old)
    expect(pantry_row(page, "Milk")).to_contain_text("On trip")
    assert trip_item_count(s5_db, "Milk") == 1
    assert trip_item_count(s5_db, "Coffee") == 1
    # Marking running low from the normal row also removes its nudge.
    running_low(page, "Tea")
    assert nudge_names(page) == ["Apple juice"], nudge_names(page)
    tap_and_wait_swap(page, nudge_box(page).get_by_role("button", name="Add Apple juice to trip"))
    expect(nudge_box(page)).to_have_count(0)
    expect(page.get_by_text("Probably running low?")).to_have_count(0)
    # Trip tab lists them, once each.
    page.get_by_role("link", name="Trip", exact=True).click()
    for name in ["Coffee", "Milk", "Tea", "Apple juice", "Bread"]:
        expect(page.get_by_role("button", name=f"Check off {name}")).to_have_count(1)


def test_s5_bought_on_active_trip_is_not_nudged(page, s5_db):
    """Checked off on the active trip (bought) but overdue by its history -> no nudge."""
    setup_nudges(page, s5_db)
    tap_and_wait_swap(page, nudge_box(page).get_by_role("button", name="Add Coffee to trip"))
    page.goto("/trip")
    check_off(page, "Coffee")

    def _age_checkoff():  # pretend that check-off was 30 days ago: still "bought"
        p = PurchaseHistory.query.filter(PurchaseHistory.trip_item_id.isnot(None)).one()
        p.purchased_at = utc_now() - timedelta(days=40)
        models_db.session.commit()
    s5_db(_age_checkoff)
    page.goto("/pantry")
    expect(pantry_row(page, "Coffee")).to_contain_text("Bought")
    assert "Coffee" not in nudge_names(page)


def test_s5_nudges_at_320_long_name_wraps(make_page, s5_db):
    page = make_page(320, 568)
    long_name = "Extra creamy organic unsweetened oat milk barista edition " + "X" * 30
    page.goto("/pantry")
    for name in ["Coffee", "Milk", long_name]:
        add_item(page, name)
    add_history(s5_db, {"Coffee": [30, 20], "Milk": [14, 7], long_name: [28, 14]})
    page.reload()
    expect(nudge_box(page)).to_be_visible()
    assert nudge_names(page) == ["Coffee", long_name, "Milk"], nudge_names(page)
    assert_no_overflow_at(page, 320, "pantry nudges 320")
    small = small_targets(page)
    shot5(page, "pantry-nudges-320")
    shot5(page, "pantry-nudges-320-full", full_page=True)
    btn = nudge_box(page).get_by_role("button", name=f"Add {long_name} to trip")
    b = btn.bounding_box()
    assert b["x"] + b["width"] <= 320, b
    assert not small, f"320 pantry tap targets under {MIN_TAP}: {small}"


# ---------------------------------------------------------------------------
# 3. Login / logout
# ---------------------------------------------------------------------------


def test_s5_login_redirect_wrong_then_right_password_returns_to_page(pw_page):
    page = pw_page()
    page.goto("/trip")
    expect(page).to_have_url(re.compile(r"/login\?next=/trip$"))
    expect(page.get_by_role("heading", name="Grocery List")).to_be_visible()
    # Tabs (and add bar) hidden on the login page.
    expect(page.get_by_role("navigation", name="Main")).to_have_count(0)
    expect(page.locator("#add-form")).to_have_count(0)
    box = password_box(page)
    expect(box).to_have_attribute("type", "password")
    expect(box).to_have_attribute("autocomplete", "current-password")
    expect(box).to_be_focused()
    assert_no_overflow(page, "login")
    assert not small_targets(page), small_targets(page)
    shot5(page, "login-390")
    # Wrong password
    log_in(page, "not the password")
    expect(page.get_by_role("alert")).to_contain_text("That password isn't right.")
    expect(password_box(page)).to_be_visible()
    expect(page.get_by_role("navigation", name="Main")).to_have_count(0)
    assert_no_overflow(page, "login wrong password")
    shot5(page, "login-wrong-password-390")
    # Right password -> back to the page I asked for.
    log_in(page)
    expect(page).to_have_url(re.compile(r"/trip$"))
    expect(page.get_by_role("navigation", name="Main")).to_be_visible()
    shot5(page, "login-success-trip")


def test_s5_login_next_to_other_site_goes_to_pantry(pw_page):
    page = pw_page()
    page.goto("/login?next=//evil.example/steal")
    log_in(page)
    expect(page).to_have_url(re.compile(r"^http://127\.0\.0\.1:\d+/pantry$"))


def test_s5_logout_at_bottom_of_pantry_and_back_shows_no_data(pw_page):
    page = pw_page()
    page.goto("/pantry")
    log_in(page)
    expect(page).to_have_url(re.compile(r"/pantry$"))
    for i in range(8):
        add_item(page, f"Secret staple {i}")
    logout = page.get_by_role("button", name="Log out")
    expect(logout).to_have_count(1)
    # At the bottom: below the last pantry row, reachable above the add bar.
    scroll_to_end(page)
    lb = logout.bounding_box()
    last = page.locator("#page-content > ul > li").last.bounding_box()
    assert lb["y"] >= bottom_of(last), (lb, last)
    assert bottom_of(lb) <= bottom_stack(page).bounding_box()["y"], "Log out hidden under the add bar"
    assert lb["height"] >= MIN_TAP and lb["width"] >= MIN_TAP, lb
    shot5(page, "pantry-logout-button")
    logout.click()
    expect(page).to_have_url(re.compile(r"/login$"))
    expect(page.get_by_text("Secret staple 0")).to_have_count(0)
    # Back must not reveal the list.
    page.go_back()
    expect(page).to_have_url(re.compile(r"/login"))
    expect(password_box(page)).to_be_visible()
    expect(page.get_by_text("Secret staple")).to_have_count(0)
    shot5(page, "after-logout-back")
    # Pages need login again.
    page.goto("/trip")
    expect(page).to_have_url(re.compile(r"/login\?next=/trip$"))


def test_s5_htmx_tap_after_session_ended_goes_to_login_and_changes_nothing(pw_page, pw_server):
    page = pw_page()
    page.goto("/pantry")
    log_in(page)
    add_item(page, "Butter")
    # Session ends (cookie gone) while the page stays open.
    page.context.clear_cookies()
    pantry_row(page, "Butter").get_by_role("button", name="Running low").click()
    expect(page).to_have_url(re.compile(r"/login"))
    expect(password_box(page)).to_be_visible()
    shot5(page, "htmx-tap-after-logout")

    def _on_trip():
        return TripItem.query.count()
    assert pw_server.db(_on_trip) == 0


# ---------------------------------------------------------------------------
# 4. Every screen still fine: overflow, 44x44 tap targets, safe areas
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", ["phone", "small", "desktop"])
def test_s5_login_page_sizes(pw_page, size):
    w, _ = SIZES[size]
    page = pw_page(size)
    page.goto("/pantry")
    expect(password_box(page)).to_be_visible()
    assert_no_overflow_at(page, w, f"login {size}")
    assert_safe_bottom(page, f"login {size}")
    small = small_targets(page)
    log_in(page, "wrong")
    expect(page.get_by_role("alert")).to_be_visible()
    assert_no_overflow_at(page, w, f"login wrong {size}")
    small += small_targets(page)
    if size != "phone":
        shot5(page, f"login-wrong-{size}-{w}")
    assert not small, f"login {size}: tap targets under {MIN_TAP}: {small}"


@pytest.mark.parametrize("size", ["phone", "small", "desktop"])
def test_s5_all_screens_overflow_tap_targets_safe_area(geo_page, fake_overpass, s5_db, size):
    fake_overpass(THREE_SHOPS)
    w, _ = SIZES[size]
    page = geo_page(accuracy=500, size=size)
    page.goto("/pantry")
    for name in ["Coffee", "Milk", "Bread", "Peanut butter crunchy extra large family size jar"]:
        add_item(page, name)
    add_history(s5_db, {"Coffee": [30, 20], "Milk": [14, 7],
                        "Peanut butter crunchy extra large family size jar": [28, 14]})
    page.reload()
    expect(nudge_box(page)).to_be_visible()
    assert len(nudge_names(page)) == 3, nudge_names(page)
    problems = {}

    def check(where):
        assert_no_overflow_at(page, w, f"{size} {where}")
        assert_safe_bottom(page, f"{size} {where}")
        s = small_targets(page)
        if s:
            problems[where] = s

    check("pantry-nudges")
    shot5(page, f"screens-{size}-{w}-pantry")
    running_low(page, "Bread")
    page.get_by_role("link", name="Trip", exact=True).click()
    check("trip")
    page.get_by_role("button", name=re.compile(r"Start trip")).click()
    wait_nearby_list(page)
    check("store-picker")
    shot5(page, f"screens-{size}-{w}-store-picker")
    choose_nearby(page, "Corner Grocer")
    check("trip-with-store")
    check_off_expect_picker(page, "Bread")
    check("aisle-picker")
    assert_panel_docked_above_tabs(page, f"{size} aisle picker")
    shot5(page, f"screens-{size}-{w}-aisle-picker")
    assert not problems, f"{size}: tap targets under {MIN_TAP}x{MIN_TAP}: {problems}"


# ---------------------------------------------------------------------------
# Stage 6: receipt scanning with the real in-browser reader (Tesseract.js)
# ---------------------------------------------------------------------------

# A MADE-UP receipt, drawn as an image the way a phone photo of a clean
# receipt looks (black monospace text on white). Real crumpled receipts
# read worse; this checks the whole path works, not recognition quality.
SAMPLE_RECEIPT_LINES = [
    "FRESH MARKET #212",
    "MILK 2% GAL            3.49",
    "BANANAS                1.29",
    "LG EGGS 12CT           3.29",
    "TOTAL                  8.07",
    "VISA                   8.07",
]


def receipt_photo(browser, tmp_path, date_line):
    context = browser.new_context(viewport={"width": 600, "height": 500})
    drawing = context.new_page()
    text = "\n".join(SAMPLE_RECEIPT_LINES + [date_line])
    drawing.set_content(
        "<pre style='font: 28px/1.5 monospace; margin: 30px; color: #000; background: #fff'>"
        + text + "</pre>")
    path = tmp_path / "receipt.png"
    drawing.screenshot(path=str(path), full_page=True)
    context.close()
    return path


def test_s6_scan_receipt_photo_review_and_save(page, browser, tmp_path):
    from datetime import date
    page.goto("/pantry")
    add_item(page, "Milk")
    add_item(page, "Eggs")

    page.get_by_role("link", name=re.compile("Scan a receipt")).click()
    expect(page.get_by_role("heading", name="Scan a receipt")).to_be_visible()
    # The scan button appears once Tesseract.js has loaded from the CDN.
    expect(page.locator("#receipt-scanner")).to_be_visible(timeout=30_000)

    today = date.today()
    page.locator("#receipt-photo").set_input_files(str(receipt_photo(browser, tmp_path, f"{today:%m/%d/%Y}")))
    # First run downloads the reading engine (~7 MB), so allow time.
    expect(page.locator("#receipt-status")).to_contain_text("Done", timeout=120_000)
    text = page.locator("#receipt-text").input_value()
    assert "MILK" in text and "EGGS" in text
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, "stage6-receipt-read.png"), full_page=True)

    page.get_by_role("button", name="Review").click()
    expect(page.get_by_role("heading", name="Check your receipt")).to_be_visible()
    names = [field.input_value() for field in page.locator("input[name^=name_]").all()]
    assert "Milk" in names and "Eggs" in names
    assert not any("TOTAL" in name.upper() or "VISA" in name.upper() for name in names)
    page.screenshot(path=os.path.join(SHOTS, "stage6-receipt-review.png"), full_page=True)

    page.get_by_role("button", name="Save purchases").click()
    expect(page.locator("[role=status]").first).to_contain_text("Saved 3 purchases")
    expect(page.get_by_role("heading", name="Scan a receipt")).to_be_visible()


def test_s6_receipt_page_works_without_the_scanner(page):
    """If Tesseract.js can't load (offline), typing the receipt still works."""
    page.route("**/tesseract.min.js", lambda route: route.abort())
    page.goto("/receipts")
    expect(page.locator("#receipt-scanner")).to_be_hidden()
    page.locator("#receipt-text").fill("MILK 3.49\nTOTAL 3.49")
    page.get_by_role("button", name="Review").click()
    expect(page.locator("input[name=name_0]")).to_have_value("Milk")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
