"""Flask routes for the grocery app.

Routes are deliberately thin: read the form, call services.py, render.
Every action works two ways:
- With HTMX (normal use): a POST returns just the refreshed list, which
  HTMX swaps into the page without a full reload.
- Without HTMX (e.g. JavaScript blocked): a POST redirects back to the page.

If a service raises GroceryError (e.g. "Please type an item name."), the
handler at the bottom of this file shows that message, so the routes
themselves don't need try/except.
"""

import hashlib
import hmac
import os
import secrets
import time
from datetime import timedelta

from dotenv import load_dotenv
from flask import (
    Blueprint,
    Flask,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect

import services
import store_finder
from models import db, upgrade_database

# Paths are based on this file's location, not on the folder the app was
# started from. Otherwise "python grocery-app/app.py" from another folder
# would quietly create a second, empty database somewhere else.
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(PROJECT_DIR, "instance")

# Read settings from the .env file next to this one, if there is one. (By
# path, so it's also found when a web host starts the app from elsewhere.)
load_dotenv(os.path.join(PROJECT_DIR, ".env"))

# Values that must never be used as a real secret key in production.
PLACEHOLDER_SECRET_KEYS = {"", "change-me", "changeme", "secret", "dev"}

# A shorter password could be guessed by trying many in a row.
MIN_PASSWORD_LENGTH = 12
# How long a phone stays logged in. Long, because typing a password in the
# middle of a store is annoying. "Log out" (bottom of Pantry) ends it early.
LOGIN_LASTS = timedelta(days=90)
# Each wrong password waits this long, so guessing is very slow.
WRONG_PASSWORD_DELAY_SECONDS = 1.0

csrf = CSRFProtect()
pages = Blueprint("pages", __name__)


def create_app(test_config=None):
    """Build the Flask app. Tests pass test_config to use a temporary database."""
    app = Flask(__name__, instance_path=INSTANCE_DIR)
    os.makedirs(app.instance_path, exist_ok=True)

    is_production = os.environ.get("APP_ENV") == "production"
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", ""),
        # "or": an empty DATABASE_URL= line means "use the default" too.
        SQLALCHEMY_DATABASE_URI=os.environ.get("DATABASE_URL")
        or "sqlite:///" + os.path.join(app.instance_path, "grocery.db"),
        # CSRF tokens normally expire after an hour; a long shopping trip
        # shouldn't make the buttons stop working.
        WTF_CSRF_TIME_LIMIT=None,
        # In production, cookies only travel over HTTPS. "Lax" stops them
        # being sent along with form posts started by other websites.
        SESSION_COOKIE_SECURE=is_production,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=LOGIN_LASTS,
        # Empty = no login needed (fine on your own computer). Required in production.
        APP_PASSWORD=os.environ.get("APP_PASSWORD", ""),
        IS_PRODUCTION=is_production,
    )
    # Test settings are applied BEFORE the checks below, so a developer's
    # .env can't break the test suite. Tests also start with no password
    # (unless a test sets one), for the same reason.
    if test_config:
        app.config["APP_PASSWORD"] = ""
        app.config.update(test_config)

    secret_key = app.config["SECRET_KEY"]
    if not secret_key:
        if is_production:
            raise RuntimeError("SECRET_KEY must be set in production.")
        app.config["SECRET_KEY"] = load_or_create_local_secret_key(app.instance_path)
    elif is_production and (secret_key in PLACEHOLDER_SECRET_KEYS or len(secret_key) < 32):
        raise RuntimeError("SECRET_KEY is too weak. Use at least 32 random characters.")

    # Online, the app must have a password. Refusing to start is safer than
    # quietly running with my grocery data open to the whole internet.
    # (Tests skip this unless they set a password themselves, so a
    # developer's APP_ENV=production can't break the test suite.)
    checking_password = test_config is None or "APP_PASSWORD" in test_config
    # strip(): twelve spaces is 12 characters, but not a password.
    if is_production and checking_password and len(app.config["APP_PASSWORD"].strip()) < MIN_PASSWORD_LENGTH:
        raise RuntimeError(
            f"APP_PASSWORD must be set in production, at least {MIN_PASSWORD_LENGTH} characters."
        )

    if is_production:
        # Debug mode shows code and error details in the browser. Flask turns
        # it on by itself if FLASK_DEBUG=1 is in the environment (or .env), so
        # switch it off here, whichever way the web host starts the app.
        app.debug = False

    db.init_app(app)
    csrf.init_app(app)

    with app.app_context():
        # Creates any missing tables. It never changes or drops existing
        # tables, so it is safe on every start. (It also means a changed
        # column in a later stage needs a small migration; see README.)
        db.create_all()
        upgrade_database()  # changes create_all can't make (see models.py)

    # {{ meters|distance }} in templates -> "80 m" / "1.4 km".
    app.add_template_filter(store_finder.format_distance, "distance")
    app.register_blueprint(pages)
    register_error_handlers(app)
    app.before_request(require_login)
    app.after_request(add_security_headers)
    app.context_processor(lambda: {"login_enabled": login_enabled()})
    return app


# ---------------------------------------------------------------------------
# Login: one password for the whole app (it's a single-person app, so no
# user accounts). Kept small on purpose.
# ---------------------------------------------------------------------------


def login_enabled():
    return bool(current_app.config["APP_PASSWORD"])


def password_fingerprint():
    """A short code that changes whenever APP_PASSWORD changes.

    Saved in the login cookie and checked on every request, so changing
    the password logs out every phone that used the old one.
    """
    key = current_app.config["SECRET_KEY"].encode()
    password = current_app.config["APP_PASSWORD"].encode()
    return hmac.new(key, password, hashlib.sha256).hexdigest()[:32]


def is_logged_in():
    saved = session.get("login", "")
    return hmac.compare_digest(saved, password_fingerprint())


def require_login():
    """Runs before every request: send visitors who aren't logged in to /login."""
    if not login_enabled() or is_logged_in():
        return None
    # The login page itself and the CSS must work without logging in.
    if request.endpoint in ("pages.login", "static"):
        return None
    # Come back here after logging in, but only to whole pages: a button's
    # address (POST) or an HTMX snippet can't be opened as a page.
    if request.method == "GET" and not is_htmx_request():
        login_url = url_for("pages.login", next=request.full_path.rstrip("?"))
    else:
        login_url = url_for("pages.login")
    if is_htmx_request():
        # A tap on a page left open after logging out: HTMX would ignore a
        # normal redirect, so ask it to load the login page instead.
        return "Please log in.", 401, {"HX-Redirect": login_url}
    return redirect(login_url)


LOCAL_ONLY_HOSTS = {"127.0.0.1", "localhost", "::1"}


def check_host_is_safe(host, password):
    """Refuse to share the app on the network (e.g. HOST=0.0.0.0) without a password.

    Otherwise anyone on the same Wi-Fi could open and change the list.
    """
    if host not in LOCAL_ONLY_HOSTS and not password.strip():
        raise RuntimeError(
            f"HOST={host} lets other devices on your network open the app. "
            "Set APP_PASSWORD in .env first (or use HOST=127.0.0.1)."
        )


def safe_next_page(next_page):
    """Only go back to pages on THIS site after logging in.

    Without this check, a link like /login?next=https://evil.example could
    send me to another website straight after I log in.
    """
    if not next_page or not next_page.startswith("/") or next_page.startswith("//"):
        return url_for("pages.pantry")
    # Browsers quietly drop tabs and line breaks from addresses and read a
    # backslash as "/", so "/<tab>/evil.example" or "/\\evil.example" would
    # really mean "//evil.example": another website. Plain paths never need
    # those characters, so refuse any address that has one.
    if "\\" in next_page or any(character.isspace() or ord(character) < 32 or ord(character) == 127
                                for character in next_page):
        return url_for("pages.pantry")
    return next_page


def add_security_headers(response):
    """Standard browser safety settings, added to every response."""
    # Don't guess file types (stops some tricks with uploaded-looking content).
    response.headers["X-Content-Type-Options"] = "nosniff"
    # No other website may show this app inside a frame (stops click tricks).
    response.headers["X-Frame-Options"] = "DENY"
    # Don't tell other sites which page of the app a link was clicked on.
    response.headers["Referrer-Policy"] = "same-origin"
    # Only this site may ask for location; nobody may use the camera or mic.
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(), microphone=()"
    # The pages may only send data to this site, and fetch from the pinned
    # CDN. Above all for the receipt reader: it runs CDN code next to my
    # photo, and this stops that code sending it anywhere else. (Only
    # connect-src: a full policy would block the Tailwind CDN's styles.)
    response.headers["Content-Security-Policy"] = "connect-src 'self' https://cdn.jsdelivr.net"
    if current_app.config["IS_PRODUCTION"]:
        # Tell browsers to always use HTTPS for this site from now on.
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    if login_enabled() and request.endpoint != "static":
        # Don't keep copies of private pages: after logging out, the Back
        # button shouldn't show my list again.
        response.headers["Cache-Control"] = "no-store"
    return response


def load_or_create_local_secret_key(instance_path):
    """For local use without a .env: make a random key once and reuse it.

    Reusing it means pages that are already open keep working after the
    app restarts (their CSRF tokens stay valid).
    """
    key_file = os.path.join(instance_path, "secret_key")
    if os.path.exists(key_file):
        with open(key_file) as file:
            return file.read().strip()
    key = secrets.token_hex(32)
    # 0o600 = only my user account can read the file.
    file_handle = os.open(key_file, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(file_handle, "w") as file:
        file.write(key)
    return key


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def is_htmx_request():
    return request.headers.get("HX-Request") == "true"


def current_page():
    """Which list ("pantry" or "trip") this request should show afterwards.

    Used by the error handler, which doesn't know which route failed.
    All Trip actions live under /trip-items/... or /trips/..., which both
    start with "/trip"; the add bar says which page it's on in a form field.
    """
    if request.path.startswith("/stores"):
        return "stores"
    if request.path.startswith("/trip"):
        return "trip"
    if request.form.get("page") == "trip":
        return "trip"
    return "pantry"


def show_page(page, message=None, error=None, **form_state):
    """Return the refreshed list for an HTMX request, or redirect otherwise.

    `form_state` passes what I typed back to the template after an error,
    so I don't have to type it again, e.g. editing={"id": 3, "name": "Mlik"}.
    """
    if not is_htmx_request():
        if error:
            flash(error, "error")
        elif message:
            flash(message, "success")
        return redirect(url_for(f"pages.{page}"))

    if page == "trip":
        html = render_template(
            "partials/trip_content.html", **trip_context(),
            message=message, error=error, **form_state,
        )
    elif page == "stores":
        html = render_template(
            "partials/stores_content.html", **stores_context(),
            message=message, error=error, **form_state,
        )
    else:
        html = render_template(
            "partials/pantry_content.html", **pantry_context(),
            message=message, error=error, **form_state,
        )
    # Whatever was tapped (a row, a suggestion, the add bar), the answer
    # always replaces the whole list. Saying so here means the templates
    # can't get it wrong.
    headers = {"HX-Retarget": "#page-content", "HX-Reswap": "outerHTML"}
    return html, 200, headers


def pantry_context():
    """The values the Pantry templates need."""
    return {
        "pantry_rows": services.get_pantry_rows(),
        "restock_suggestions": services.get_restock_suggestions(),
        "categories": services.CATEGORIES,
        "auto_add_due": services.setting_is_on(services.AUTO_ADD_DUE),
    }


def trip_context():
    """The values the Trip templates need."""
    trip, to_buy, bought = services.get_trip_lists()
    done, total, percent = services.trip_progress(to_buy, bought)
    # With a store chosen, group by where things are in THAT store;
    # without one, by category.
    if trip is not None and trip.store is not None:
        groups, locations = services.group_by_location(to_buy, trip.store)
    else:
        groups, locations = services.group_by_category(to_buy), {}
    return {
        "trip": trip,
        "to_buy": to_buy,
        "to_buy_groups": groups,
        "locations": locations,
        "bought": bought,
        "done_count": done,
        "total_count": total,
        "percent_done": percent,
        "current_store": trip.store if trip else None,
    }


def stores_context():
    """The values the store picker needs (the "Near you" list loads separately)."""
    lists = services.get_store_picker_lists()
    return {
        "favorites": lists["favorites"],
        "recent": lists["recent"],
        "current_store": services.get_current_store(),
    }


def go_to_trip(message):
    """After choosing a store: show the Trip page with a message.

    HX-Redirect makes HTMX load the whole Trip page (it's a different page,
    not a refresh of the current list).
    """
    flash(message, "success")
    if is_htmx_request():
        return "", 200, {"HX-Redirect": url_for("pages.trip")}
    return redirect(url_for("pages.trip"))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@pages.get("/")
def home():
    return redirect(url_for("pages.pantry"))


@pages.get("/pantry")
def pantry():
    return render_template("pantry.html", active_tab="pantry", **pantry_context())


@pages.route("/login", methods=["GET", "POST"])
def login():
    next_page = safe_next_page(request.values.get("next"))
    if not login_enabled() or is_logged_in():
        return redirect(next_page)
    error = None
    if request.method == "POST":
        typed = request.form.get("password", "")
        # compare_digest takes the same time however much of the password
        # is right, so timing can't reveal it letter by letter.
        if hmac.compare_digest(typed.encode(), current_app.config["APP_PASSWORD"].encode()):
            session.clear()  # a fresh cookie for the new login
            session["login"] = password_fingerprint()
            session.permanent = True  # stay logged in for LOGIN_LASTS
            return redirect(next_page)
        time.sleep(WRONG_PASSWORD_DELAY_SECONDS)
        error = "That password isn't right."
    status = 401 if error else 200
    return render_template("login.html", error=error, next_page=next_page, hide_nav=True), status


@pages.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("pages.login"))


@pages.get("/trip")
def trip():
    return render_template("trip.html", active_tab="trip", **trip_context())


@pages.get("/stores")
def stores():
    """The store picker. ?locate=1 starts a location search straight away
    (that's what the Trip page's "Start trip" button links to)."""
    return render_template(
        "stores.html", active_tab="trip", hide_add_bar=True,
        auto_locate=request.args.get("locate") == "1", **stores_context(),
    )


@pages.post("/stores/nearby")
def nearby_stores():
    """The browser sends my location here (in the POST body, never the URL).

    Answers with the "Near you" list, or, when one store is clearly the
    one I'm at, picks it and goes straight to the Trip page.
    """
    problem = request.form.get("problem")
    if problem:
        # The browser couldn't get a location (permission denied, etc.).
        return render_template("partials/nearby_stores.html", problem=problem)

    try:
        chosen, nearby = services.locate_store(
            request.form.get("latitude"), request.form.get("longitude"), request.form.get("accuracy"),
            allow_auto_pick=request.form.get("auto_pick") != "0",
        )
    except store_finder.StoreLookupError as failure:
        return render_template("partials/nearby_stores.html", lookup_error=str(failure))

    if chosen is not None:
        return go_to_trip(f"📍 You're at {chosen.name}. Not right? Tap Change.")
    return render_template("partials/nearby_stores.html", nearby=nearby)


@pages.post("/stores/<int:store_id>/choose")
def choose_store(store_id):
    store = services.choose_store_for_trip(store_id)
    return go_to_trip(f"Shopping at {store.name}.")


@pages.post("/stores/choose-nearby")
def choose_nearby_store():
    form = request.form
    store = services.pick_nearby_store(
        form.get("osm_id"), form.get("name"), form.get("chain_name"),
        form.get("address"), form.get("latitude"), form.get("longitude"),
    )
    services.choose_store_for_trip(store.id)
    return go_to_trip(f"Shopping at {store.name}.")


@pages.post("/stores/manual")
def add_manual_store():
    form = request.form
    try:
        store = services.add_manual_store(form.get("name"), form.get("chain_name"), form.get("address"))
    except services.GroceryError as problem:
        # Keep what I typed in the form so I can fix it.
        return show_page("stores", error=str(problem), manual_form=form)
    services.choose_store_for_trip(store.id)
    return go_to_trip(f"Added {store.name}. Shopping there now.")


@pages.post("/stores/<int:store_id>/favorite")
def favorite_store(store_id):
    # "1" = make it a favorite, "0" = not; anything else (an old page) = flip it.
    choice = request.form.get("favorite")
    if choice == "1":
        wanted = True
    elif choice == "0":
        wanted = False
    else:
        wanted = None
    store = services.toggle_favorite(store_id, wanted)
    word = "Added to" if store.is_favorite else "Removed from"
    message = f"{word} favorites: {store.name}."
    if not is_htmx_request():
        return show_page("stores", message=message)
    # Only refresh Favorites + Recent, so "Near you" results I already
    # loaded stay on screen. Starring can move a store INTO Recent; if it's
    # also in the "Near you" list on screen (the star button sends those
    # ids as shown_store_id), remove it there so it isn't listed twice.
    shown_nearby_ids = set(request.form.getlist("shown_store_id", type=int))
    now_listed_above = shown_nearby_ids & services.saved_store_ids_listed()
    html = render_template(
        "partials/saved_stores.html", **stores_context(),
        favorite_message=message, remove_from_nearby=sorted(now_listed_above),
    )
    return html, 200, {"HX-Retarget": "#saved-stores", "HX-Reswap": "outerHTML"}


@pages.get("/items/suggest")
def suggest_items():
    """Autocomplete list for the add bar (HTMX asks for it as I type)."""
    suggestions = services.suggest_items(request.args.get("name", ""))
    return render_template("partials/suggestions.html", suggestions=suggestions)


# ---------------------------------------------------------------------------
# Actions (all POST, all protected by CSRF)
# ---------------------------------------------------------------------------


@pages.post("/items")
def add_item():
    page = current_page()
    as_staple = request.form.get("kind", "staple") == "staple"
    also_to_trip = request.form.get("also_trip") == "1"
    add_to_trip = services.should_add_to_trip(page, as_staple, also_to_trip)
    _, message = services.add_item(request.form.get("name"), as_staple, add_to_trip)
    if not is_htmx_request():
        return show_page(page, message=message)

    html, status, headers = show_page(page, message=message)
    # Also empty the suggestion list. This is an "out of band" swap: HTMX
    # puts it into #suggestions as part of the same update. (Emptying it
    # from JavaScript earlier removed the tapped suggestion button before
    # HTMX had finished with it, and the list never refreshed.)
    html += '<div id="suggestions" hx-swap-oob="innerHTML"></div>'
    # Tells the add bar it worked, so it clears the text box. On an error
    # this isn't sent, so what I typed stays there to fix.
    headers["HX-Trigger"] = "item-added"
    return html, status, headers


@pages.post("/items/<int:item_id>/running-low")
def running_low(item_id):
    message = services.mark_running_low(item_id)
    return show_page("pantry", message=message)


@pages.post("/items/<int:item_id>/edit")
def edit_item(item_id):
    name = request.form.get("name")
    category = request.form.get("category")
    try:
        item = services.update_staple(item_id, name, category)
    except services.GroceryError as problem:
        # Unlike other actions, keep the edit panel open with what I typed,
        # so I can fix it instead of starting again.
        return show_page("pantry", error=str(problem), editing={"id": item_id, "name": name})
    return show_page("pantry", message=f"Saved {item.display_name}.")


@pages.post("/items/<int:item_id>/remove")
def remove_item(item_id):
    item = services.remove_staple(item_id)
    return show_page("pantry", message=f"Removed {item.display_name} from your pantry.",
                     undo_url=url_for("pages.restore_item", item_id=item.id))


@pages.post("/items/<int:item_id>/restore")
def restore_item(item_id):
    return show_page("pantry", message=services.restore_staple(item_id))


@pages.post("/settings/auto-add")
def auto_add_setting():
    turned_on = request.form.get("auto_add") == "1"
    services.set_setting(services.AUTO_ADD_DUE, turned_on)
    message = ("New trips will start with what's probably running low." if turned_on
               else "New trips will start empty.")
    return show_page("pantry", message=message)


# ---------------------------------------------------------------------------
# Receipts (Stage 6)
# ---------------------------------------------------------------------------


def receipts_page(**values):
    """The receipt page: scan or paste, review, and "Most bought"."""
    return render_template(
        "receipts.html", active_tab="pantry", hide_add_bar=True,
        most_bought=services.most_bought(), stores=services.all_stores(),
        current_store=services.get_current_store(), pantry_names=services.all_item_names(), **values,
    )


@pages.get("/receipts")
def receipts():
    # Right after saving, ?saved=<id> puts an Undo button on the message.
    saved_id = request.args.get("saved", type=int)
    if saved_id and services.get_row(services.ReceiptImport, saved_id):
        return receipts_page(undo_url=url_for("pages.undo_receipt", receipt_id=saved_id))
    return receipts_page()


@pages.post("/receipts/review")
def review_receipt():
    review = services.review_receipt(request.form.get("receipt_text"))
    if not review["rows"]:
        return receipts_page(error="No product lines found. Try a sharper photo, or type the items in the box.",
                             receipt_text=request.form.get("receipt_text", "")[:services.MAX_RECEIPT_TEXT])
    return receipts_page(review=review,
                         lines_left_out=services.receipt_lines_left_out(request.form.get("receipt_text")))


def rows_from_review_form(form):
    """The review screen's rows, numbered 0, 1, 2... in the form."""
    rows = []
    for index in range(services.MAX_RECEIPT_LINES):
        if f"raw_{index}" not in form:
            break
        rows.append({
            "raw": form.get(f"raw_{index}"),
            "name": form.get(f"name_{index}"),
            "detail": form.get(f"detail_{index}"),
            "include": form.get(f"include_{index}") == "1",
        })
    return rows


@pages.post("/receipts/save")
def save_receipt():
    form = request.form
    rows = rows_from_review_form(form)
    try:
        message, receipt_id = services.import_receipt(rows, form.get("purchased_on"),
                                                      form.get("store_id", type=int))
    except services.GroceryError as problem:
        # Show the review again with everything I typed, so nothing is lost.
        review = services.review_from_form(rows, form.get("purchased_on"))
        return receipts_page(review=review, error=str(problem), chosen_store_id=form.get("store_id", type=int))
    flash(message, "success")
    return redirect(url_for("pages.receipts", saved=receipt_id))


@pages.post("/receipts/<int:receipt_id>/undo")
def undo_receipt(receipt_id):
    flash(services.undo_receipt(receipt_id), "success")
    if is_htmx_request():
        # The Undo button is an HTMX form; ask it to load the whole page again.
        response = make_response("", 204)
        response.headers["HX-Redirect"] = url_for("pages.receipts")
        return response
    return redirect(url_for("pages.receipts"))


@pages.post("/items/<int:item_id>/make-staple")
def make_staple(item_id):
    flash(services.make_staple(item_id), "success")
    return redirect(url_for("pages.receipts"))


@pages.post("/items/<int:item_id>/not-yet")
def not_yet(item_id):
    return show_page("pantry", message=services.snooze_suggestion(item_id))


@pages.post("/trip-items/<int:trip_item_id>/check")
def check_item(trip_item_id):
    trip_item = services.check_off(trip_item_id)
    message = f"Got {trip_item.item.display_name}."
    # The first time I buy something at a store, ask where it was. Only
    # with HTMX: without JavaScript the page reloads and I can use 📍 instead.
    if is_htmx_request() and services.needs_aisle_prompt(trip_item):
        return show_page("trip", message=message, aisle_picker=services.aisle_picker(trip_item.id))
    return show_page("trip", message=message)


@pages.get("/trip-items/<int:trip_item_id>/aisle")
def edit_aisle(trip_item_id):
    """Open the aisle picker for an item (the 📍 button)."""
    picker = services.aisle_picker(trip_item_id)
    if is_htmx_request():
        return show_page("trip", aisle_picker=picker)
    return render_template("trip.html", active_tab="trip", **trip_context(), aisle_picker=picker)


@pages.post("/trip-items/<int:trip_item_id>/aisle")
def save_aisle(trip_item_id):
    form = request.form
    try:
        message = services.save_location_from_picker(
            trip_item_id,
            aisle_number=form.get("aisle_number"),
            section_label=form.get("section_label"),
            typed_text=form.get("typed_location"),
            clear=form.get("clear") == "1",
            picker_store_id=form.get("store_id"),
        )
    except services.GroceryError as problem:
        # Keep the picker open with what I typed, so I can fix it.
        picker = services.aisle_picker(trip_item_id)
        typed = form.get("typed_location", "")
        if is_htmx_request():
            return show_page("trip", error=str(problem), aisle_picker=picker, typed_location=typed)
        return render_template("trip.html", active_tab="trip", **trip_context(),
                               error=str(problem), aisle_picker=picker, typed_location=typed)
    return show_page("trip", message=message)


@pages.post("/trip-items/<int:trip_item_id>/undo")
def undo_item(trip_item_id):
    trip_item = services.undo_check_off(trip_item_id)
    return show_page("trip", message=f"{trip_item.item.display_name} is back on your list.")


@pages.post("/trip-items/<int:trip_item_id>/remove")
def remove_trip_item(trip_item_id):
    item_id = services.item_id_on_trip_row(trip_item_id)  # for Undo, before it's gone
    name = services.remove_from_trip(trip_item_id)
    return show_page("trip", message=f"Removed {name} from this trip.",
                     undo_url=url_for("pages.put_back_item", item_id=item_id))


@pages.post("/items/<int:item_id>/put-back")
def put_back_item(item_id):
    return show_page("trip", message=services.put_back_on_trip(item_id))


@pages.post("/trips/<int:trip_id>/finish")
def finish_trip(trip_id):
    carry_over = request.form.get("carry_over") == "1"
    message = services.finish_trip(trip_id, carry_over)
    if message == services.ALREADY_FINISHED:
        # Finished by a double tap or the other phone: nothing to undo HERE.
        return show_page("trip", message=message)
    return show_page("trip", message=message,
                     undo_url=url_for("pages.reopen_trip", trip_id=trip_id))


@pages.post("/trips/<int:trip_id>/reopen")
def reopen_trip(trip_id):
    return show_page("trip", message=services.reopen_trip(trip_id))


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def register_error_handlers(app):
    """Friendly errors. Internal details go to the server log, never the user."""

    @app.errorhandler(services.GroceryError)
    def handle_grocery_error(error):
        # Expected problems (bad name, item already gone...): show the
        # message above the list, like any other feedback.
        return show_page(current_page(), error=str(error))

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        message = "This page was out of date, so nothing was changed. Please reload and try again."
        if app.config["IS_PRODUCTION"] and not request.is_secure:
            # In production the login cookie only travels over HTTPS, so on
            # a plain http:// address every form fails this way. Reloading
            # can't fix that; say what will.
            current_app.logger.warning("Form refused on plain http in production: %s", error.description)
            message = "This app only works over a secure connection. Open it with https:// instead of http://."
        return friendly_error(message, 400)

    @app.errorhandler(404)
    def handle_not_found(error):
        return friendly_error("That page doesn't exist.", 404)

    @app.errorhandler(405)
    def handle_wrong_method(error):
        return friendly_error("That action isn't allowed.", 405)

    @app.errorhandler(500)
    def handle_server_error(error):
        # Undo any half-finished database changes. (Flask has already
        # written the details to the server log.)
        db.session.rollback()
        return friendly_error("Something went wrong. Please try again.", 500)


def friendly_error(message, status_code):
    """Show a friendly error page with the right status code.

    HTMX doesn't swap in error responses, so on its own a failed tap would
    seem to do nothing. For HTMX requests we add HX-Refresh, which makes
    the browser reload the page; the reloaded page shows the message (via
    flash) and has fresh, valid forms.
    """
    if is_htmx_request() and status_code >= 500 and request.path == url_for("pages.nearby_stores"):
        # Not for the store search: the picker's address may contain
        # ?locate=1, so a reload would search again, fail again, reload
        # again... location.js shows a "Try again" message instead.
        return message, status_code
    if is_htmx_request():
        flash(message, "error")
        # Plain text, not error.html: rendering a page here would use up
        # the flashed message before the reloaded page could show it.
        return message, status_code, {"HX-Refresh": "true"}
    return render_template("error.html", message=message), status_code


if __name__ == "__main__":
    # Debug mode shows code and allows running commands from the browser,
    # so it is only ever on when explicitly asked for, and never in production.
    debug = os.environ.get("FLASK_DEBUG") == "1" and os.environ.get("APP_ENV") != "production"
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        check_host_is_safe(host, os.environ.get("APP_PASSWORD", ""))
    except RuntimeError as problem:
        # A plain sentence instead of a long Python traceback.
        raise SystemExit(f"Not starting: {problem}")
    # 5001, not Flask's usual 5000: macOS uses 5000 for AirPlay.
    port = int(os.environ.get("PORT", "5001"))
    create_app().run(host=host, port=port, debug=debug)
