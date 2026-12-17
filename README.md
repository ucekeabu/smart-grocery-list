# Smart Grocery List

A minimalist, mobile-first grocery list built with Flask, SQLite, Jinja and HTMX.

**Current state: MVP complete.** All 5 stages plus the receipt scanner (Stage 6) are built:
Pantry ↔ Trip loop, shopping-mode UI, stores and location, aisle learning, an adaptive
walking route, predictive restocking, receipt import and password login. See "Deploy online"
to put it on the internet with HTTPS.

**To understand how it works, read [ALGORITHMS.md](ALGORITHMS.md)**: route ordering,
restocking and receipts, with benchmark results and examples you can work through by hand.

## How it works

- **Pantry**: the staples you buy regularly. Tap **Running low** to put one on your trip.
- **Trip**: your checklist for this shopping run. Tap an item to check it off. That records
  the purchase. **Undo** removes the purchase record again. **Finish trip** clears the list
  and can carry unbought items over to your next trip.
- **Staple vs Just this once**: staples live in Pantry permanently. One-off items only appear
  on the trip, but are remembered for later. In Pantry, tick **Add to trip too** to also put a
  new staple on your list.
- **Undo instead of "Are you sure?"**: after removing something, or finishing a trip, the
  message has an **Undo** button. (Undoing a finish works for 15 minutes, and not once you've
  checked something off on the new trip, finished another trip, or added something you'd
  bought on it again.) Saving a receipt has an Undo too.
- **Finish trip** sits right under "Everything's in the cart" when you're done; mid-trip,
  **Done shopping?** at the top jumps to it.
- **A trip left open**: if you forget to tap Finish, after 12 hours without activity the old
  trip no longer blocks anything. Tapping "Running low" on something you bought on it finishes
  that old trip for you and starts a new one.
- **Add bar** (bottom of the screen): type and press Enter, or tap a suggestion. Suggestions
  come from everything you've ever added, staples and one-offs. Your Staple / Just this once
  choice stays until you change it.
- **Trip** shows a progress bar and groups items by category (Produce, Dairy, ...). Group
  headers stay at the top while you scroll. Bought items move to "In the cart".
- **Stores**: tap **Start trip** on the Trip page. The app asks your phone for its location and
  searches OpenStreetMap for grocery shops within about 2 km. If you're clearly standing in one
  store, it's picked for you; otherwise you choose from a list sorted by distance. The picker
  also shows your ★ favorites, recent stores, and a form to add a store that isn't on the map.
  Tap **Change** at the top of Trip to switch stores. Your list stays, and earlier purchases
  keep the store you bought them at.
- **Categories**: new items get a category guessed from their name (Milk → Dairy, Frozen
  spinach → Frozen). Fix a wrong guess for a staple with **Edit** in Pantry.
- **Aisles**: the first time you check something off at a store, a panel asks "Where is it?"
  (aisle 1–30, a section, or anything you type). It's optional: **Skip** saves nothing.
  Tap 📍 on any item to set, change or forget its spot later. Each physical store remembers
  its own aisles.
- **Trip order**: with a store chosen, Trip is grouped by aisle (1, 2 … 10, in number order)
  and by section, in the order you usually walk them. At a new store of a chain you know
  (another FreshWay), the app guesses from your other FreshWay visits and marks those rows
  "≈ Guess". Items with no known spot come last, grouped by category.
- **Walking order**: the app learns the order you walk each store (aisles and sections) from
  the order you checked things off on past trips. Every trip "votes" on which place comes
  before which, newer trips count more, and a small trip can't drag a section past places it
  never visited. Details and benchmark: ALGORITHMS.md.
- **Probably running low?** At the top of Pantry, the app suggests staples you usually would
  have bought again by now. It looks at the days you bought each staple, takes the gaps
  between them (several purchases on one day count once), and uses the **middle value of the
  last 5 gaps** as the usual gap, so one holiday or a next-day top-up doesn't throw it off.
  It needs at least two purchases on different days, skips items already on your trip, and
  ignores undone check-offs. It's an estimate from your habits, not a count of what's in your
  cupboard. **Add to trip** puts it on your list in one tap; **Not yet** hides it for about
  half its usual gap. An optional checkbox (off by default) adds these to each new trip
  automatically.
- **Receipts**: Pantry → **Scan a receipt**. Take a photo; your phone reads the text (the
  photo is never uploaded). Check each line: the app suggests the general product ("Milk"),
  you can fix it and add a brand or size. Saving adds the purchases to your history on the
  receipt's date. The same receipt can't be saved twice, and something you already checked off
  on a trip that day isn't counted again. Items you buy on 4+ days in 4 months are "frequent":
  they're suggested like staples and listed under **Your most bought**. You can also type or
  paste a receipt instead of taking a photo.
- **Login**: when `APP_PASSWORD` is set (required online), every page asks for that one
  password first. A phone stays logged in for 90 days; **Log out** is at the bottom of Pantry.
- **Your location** is only used for that one search. It's sent in the request body (never in
  a URL) and is not saved. Search results are kept in memory for 10 minutes so reopening the
  picker doesn't search again.

## Project layout

```
app.py          Flask routes (thin: read request → call services → render)
models.py       Database tables
services.py     All the rules (adding, checking off, finishing trips, choosing stores...)
store_finder.py Talking to OpenStreetMap: search, distances, duplicates, cache
seed.py         Optional made-up sample data for trying the app (safe to run more than once)
templates/      Jinja pages; templates/partials/ are the pieces HTMX swaps in
static/css/     Small custom CSS (Tailwind itself comes from a CDN)
route_order.py  Adaptive walking route (pure Python; see ALGORITHMS.md)
restock.py      Restock predictions (pure Python; see ALGORITHMS.md)
receipts.py     Reading receipt text and matching products (pure Python)
static/js/      app.js (connection errors, focus, Escape), location.js (browser location),
                receipt.js (reads receipt photos on the phone)
benchmarks/     Reproducible benchmarks for the route and restock algorithms, with results
ALGORITHMS.md   How the three algorithms work, why, complexity, limitations, results
tests/          pytest + Playwright tests
docs/           Requirements notes used by the testers
instance/       grocery.db lives here (created automatically, not committed)
```

## Setup (macOS / Linux)

You need **Python 3.11 or newer**. Check with `python3 --version`. The Python that comes with
macOS is 3.9, which is too old: install a current one from https://www.python.org/downloads/,
then use `python3.13` (or whichever version you installed) in the first command below.

```bash
cd grocery-app
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt   # app + test tools (requirements.txt = app only)
cp .env.example .env                  # optional locally; required in production
```

On Windows, activate with `.venv\Scripts\activate` and copy with `copy .env.example .env`.

## Database

The database file is created automatically at `instance/grocery.db` the first time the app
starts. It is always created next to `app.py`, whatever folder you start the app from.

**The app starts empty**, ready for your own staples and stores. There is nothing else to set
up: skip the rest of this section if you're using the app for real.

### Sample data (optional, only for trying the app out)

To look around with made-up data, load 10 sample staples and 3 fictional stores. Running it
again adds nothing new. Don't do this on the database you use for real shopping, because
the sample items and stores would mix with yours:

```bash
python seed.py
```

To try "Probably running low?" straight away, add some made-up past purchases (Milk and
Coffee will be suggested). This only works on a database with **no** purchase history, so it
can never mix with real purchases:

```bash
python seed.py --sample-history
```

## Run the app

```bash
python app.py
```

Open http://127.0.0.1:5001. (Port 5001 is used because macOS reserves 5000 for AirPlay.)
Press Ctrl+C in the terminal to stop the app.

Each time you open a new terminal, run `source .venv/bin/activate` again first (inside the
`grocery-app` folder); without it, `python` is the system one and can't find Flask.

### On your phone (same Wi-Fi)

Set `HOST=0.0.0.0` and an `APP_PASSWORD` in `.env` (the app refuses to start on the network
without one, because anyone on the same Wi-Fi could change your list), start the app, find your computer's local IP
(macOS: `ipconfig getifaddr en0`), and open `http://<that-ip>:5001` on your phone.
Everything works this way **except location**: browsers only share your location on HTTPS
pages (or `localhost`), and a plain `http://192.168…` address isn't HTTPS. On your phone the
picker will say so; choose a favorite or recent store, or add one by hand. Location works on
your computer at http://127.0.0.1:5001, and on your phone once the app is deployed with HTTPS
(see "Deploy online").

## Tests

Playwright needs its browser once, before the first run:

```bash
playwright install chromium
```

Then:

```bash
python -m pytest                    # everything (a few minutes)
python -m pytest tests/test_ui.py   # only the Playwright browser tests
```

Your own `.env` doesn't affect the tests, even a production one: `tests/conftest.py` clears
those settings first.

| File | What it covers |
|---|---|
| `tests/test_services.py` | Every rule in services.py, plus seeding |
| `tests/test_routes.py` | Each URL: the response and the database afterwards, CSRF, config |
| `tests/test_stores.py` | Store search, distances, duplicates, cache, store picker routes |
| `tests/test_aisles.py` | Category guessing, aisle picker, chain guesses, walking order, Trip sorting |
| `tests/test_nudges.py` | Purchase intervals, "Probably running low?", login and security settings |
| `tests/test_edge_cases.py` | Attempts to break the app: odd input, double-taps, races |
| `tests/test_route_order.py` | The walking-route algorithm on its own |
| `tests/test_restock.py` | The restock prediction maths on its own |
| `tests/test_receipts.py` | Reading receipts (made-up sample receipts), matching, saving, duplicates |
| `tests/test_swarm_fixes.py` | Bugs found by the "swarm" testers: two phones at once, stale pages, undo |
| `tests/test_mvp_unit.py`, `test_mvp_breaker.py`, `test_mvp_ui.py` | The MVP round's independent testers (logic, attacks, browser) |
| `tests/test_mvp_fixes.py` | Regression tests for the MVP code review's findings |
| `tests/test_ui.py` | Real browser at phone size (390×844), including scanning a receipt image |

Benchmarks (not tests: they print tables; see ALGORITHMS.md):

```bash
python benchmarks/route_benchmark.py
python benchmarks/restock_benchmark.py --database instance/grocery.db   # also tries your real history, read-only
```

The browser tests load Tailwind and HTMX from the internet, so they need a connection.

Every test uses its own temporary database. Tests never touch `instance/grocery.db`, and they
can't reach the real OpenStreetMap service: `tests/conftest.py` blocks it and offers a
`fake_overpass` fixture with made-up search results instead.

## Backup and restore

The whole app's data is one file: `instance/grocery.db`.

Backup (safe while the app is running, because it uses SQLite's own backup command):

```bash
mkdir -p backups
sqlite3 instance/grocery.db ".backup 'backups/grocery-$(date +%Y-%m-%d).db'"
```

`backups/` is in `.gitignore`, so backups never end up in Git.

Restore: stop the app (Ctrl+C), then copy the backup you want over the database, using its
real date in place of `YYYY-MM-DD`:

```bash
cp backups/grocery-YYYY-MM-DD.db instance/grocery.db
```

Keep a copy somewhere other than the computer or server the app runs on. On PythonAnywhere,
see "Backups online" below.

## Changing the database later

`db.create_all()` creates missing tables but never changes existing ones. The schema was designed
up front for all five stages, so no changes are expected. If one is ever needed, the stage that
needs it will include a small migration script, so your existing purchase history and aisles are kept.

## Security notes

- Secrets live in `.env`, never in code. Locally you can leave `SECRET_KEY` empty: the app makes
  one and saves it in `instance/secret_key`.
- With `APP_ENV=production` the app **refuses to start** without a `SECRET_KEY` of 32+ characters
  and an `APP_PASSWORD` of 12+ characters. Debug mode is forced off, and cookies are only sent
  over HTTPS.
- **Login**: one password for the whole app (it's a one-person app, so there are no user accounts).
  Each wrong password waits one second, so guessing a 12+ character password is hopeless. (That
  wait is a deterrent, not a lock: someone hammering the login page on PythonAnywhere's single free
  worker could make the app slow for you while they do it.) The password is compared in constant
  time.
- **Lost a phone?** Change `APP_PASSWORD` (and click Reload on PythonAnywhere): that logs out every
  device. "Log out" only logs out the phone you tap it on.
- Debug mode is always off in production, even if `FLASK_DEBUG=1` is set. Locally, the app
  refuses to start with `HOST=0.0.0.0` and no password.
- Every form and HTMX request is protected against CSRF. Jinja escapes everything you type, so
  names like `<script>` show as plain text.
- Every response tells browsers not to show the app inside other sites' frames, not to guess file
  types, to only allow location for this site, and (online) to always use HTTPS. Private pages
  aren't cached, so after logging out the Back button doesn't show your list.
- Errors show a friendly message; details only go to the server log.
- Store searches send your coordinates to the public OpenStreetMap Overpass service
  (`overpass-api.de`, or `OVERPASS_URL` in `.env`). Nothing else leaves the app.

## Deploy online (PythonAnywhere, free)

### Which host, and why

I checked the free plans of the two hosts suggested, on their own pages, in December 2026:

| | PythonAnywhere free | Render free |
|---|---|---|
| Runs Flask | Yes (1 web app, 1 worker) | Yes |
| HTTPS | Yes, on `yourname.pythonanywhere.com`, with a "Force HTTPS" switch | Yes |
| SQLite data kept after restarts | **Yes**: files live on your 512 MB disk | **No**: Render's docs say local files, including SQLite databases, are lost on every restart, redeploy or spin-down, and free services can't have a disk |
| Can reach the Overpass store search | **Yes**: `overpass-api.de` is on the free plan's allowlist (free accounts can only reach listed sites) | Yes |
| Environment variables | Yes, through a `.env` file (this app reads it itself) | Yes |
| Sleeps when idle | Not documented to. Instead, a free web app **expires after 1 month** unless you click the button on its Web tab to extend it. When it expires the app stops, but your files are kept | Spins down after 15 minutes idle, about 1 minute to wake (and loses SQLite data) |

**Recommendation: PythonAnywhere free.** Render's free plan would silently lose your purchase
history and aisles, so it isn't suitable. The catch with PythonAnywhere is the monthly extension:
put a monthly reminder in your calendar. If you'd rather not, the cheapest paid options are
PythonAnywhere Developer ($10/month at the time of writing, no expiry, no allowlist) or a Render
paid instance with a persistent disk.

Sources: [pythonanywhere.com/pricing](https://www.pythonanywhere.com/pricing/),
[Free account features](https://help.pythonanywhere.com/pages/FreeAccountsFeatures/),
[Allowlist](https://www.pythonanywhere.com/whitelist/),
[Changes to free accounts (Dec 2025)](https://blog.pythonanywhere.com/221/),
[Expiry and your files](https://blog.pythonanywhere.com/129/),
[Render free plan](https://render.com/docs/free).

### Step by step

Replace `USERNAME` with your PythonAnywhere username everywhere below.

1. **Sign up** for a free "Beginner" account at pythonanywhere.com. Your app's address will be
   `https://USERNAME.pythonanywhere.com`.
2. **Upload the code.** On your computer, in the folder that contains `grocery-app`, make a zip
   without your local database, secrets or virtual environment:

   ```bash
   zip -r grocery-app.zip grocery-app -x "grocery-app/.venv/*" "grocery-app/instance/*" "grocery-app/.env" "grocery-app/backups/*" "grocery-app/screenshots/*" "grocery-app/.git/*" "*.db" "*/__pycache__/*" "*/.pytest_cache/*"
   ```

   On PythonAnywhere, open the **Files** tab, upload `grocery-app.zip`, then open a **Bash
   console** (Consoles tab) and run:

   ```bash
   unzip grocery-app.zip && cd grocery-app
   python3.13 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   ```

   (If `python3.13` isn't found, use the newest `python3.x` the console offers, and pick the same
   version in step 4.)
3. **Create `.env`** in that console:

   ```bash
   cp .env.example .env
   python -c "import secrets; print(secrets.token_hex(32))"   # copy the output
   nano .env
   ```

   Set `SECRET_KEY=` to the copied value, `APP_ENV=production`, and `APP_PASSWORD=` to a password
   of at least 12 characters in single quotes, without `#` or `$` (a few random words is easy to
   type on a phone: `APP_PASSWORD='maple kettle sunrise'`). Save with Ctrl+O, Enter, Ctrl+X. Then
   make the file readable only by you:

   ```bash
   chmod 600 .env
   source ~/grocery-app/.venv/bin/activate   # needed again in every new console
   ```

   Don't run `seed.py` here: the app creates its empty database by itself the first time it
   starts, and `seed.py` would only add made-up sample items and stores to your real list.

4. **Create the web app.** Web tab → **Add a new web app** → Next → **Manual configuration** (not
   the "Flask" option, which makes its own sample app) → the same Python version as step 2.
   Then, on the Web tab:
   - **Virtualenv**: `/home/USERNAME/grocery-app/.venv`
   - **Source code**: `/home/USERNAME/grocery-app`
   - Click the **WSGI configuration file** link, delete everything in it, and put:

     ```python
     import sys
     sys.path.insert(0, "/home/USERNAME/grocery-app")

     from app import create_app  # app.py reads /home/USERNAME/grocery-app/.env itself
     application = create_app()
     ```

   - Turn on **Force HTTPS**.
5. Click **Reload**, open `https://USERNAME.pythonanywhere.com`, and log in. If something's
   wrong, the **error log** link on the Web tab says why (for example a missing `APP_PASSWORD`).
6. **Every month**, log in, click the button on the Web tab that extends the app, and make a
   backup (see "Backups online"). Put both in one monthly calendar reminder. If you forget to
   extend, the app stops but nothing is deleted: click the button to start it again.

Location works on your phone now, because the site is HTTPS. The first time, your phone asks
whether to share your location with the site.

### Updating the app later

Upload only the code files that changed (never `instance/`, which holds your data), then click
**Reload** on the Web tab. If `requirements.txt` changed, run `pip install -r requirements.txt`
in a Bash console first (with `source ~/grocery-app/.venv/bin/activate`).

### Backups online

**There are no automatic backups on the free plan**: new free accounts (since January 2026) can't
run scheduled tasks. So make one by hand, at least with your monthly extension click. In a Bash
console:

```bash
cd ~/grocery-app && mkdir -p backups
sqlite3 instance/grocery.db ".backup 'backups/grocery-$(date +%Y-%m-%d).db'"
```

Then download the file from the Files tab (`grocery-app/backups/`) and keep it on your computer.
To restore: click **Disable** on the Web tab, then in a Bash console (with the backup's real
date in place of `YYYY-MM-DD`):

```bash
cd ~/grocery-app && cp backups/grocery-YYYY-MM-DD.db instance/grocery.db
```

then click **Enable** / **Reload**.

## Known limitations

- Category guessing uses a fixed English keyword list: anything it doesn't know is "Other".
  One-off items' categories can't be edited (they only affect grouping until you place them).
- Aisle spots are set from the Trip list (📍); there's no separate screen to browse or edit
  every saved spot.
- No Content-Security-Policy header: the Tailwind CDN script adds styles to the page itself, which a
  strict policy would block. The CDN scripts are pinned with integrity hashes instead.
- When a login ends mid-use, the login page doesn't say why ("Enter the app password to continue").
- With several suggestions, "Probably running low?" pushes the staples list down, and each
  suggested item also appears in the list below with its own "Running low" button.
- Receipt reading uses the free in-browser reader: crumpled or faded receipts read badly, so
  every line is checked by you before saving. The abbreviation list is small and US-centric,
  dates must be month-first, and only English is read. The first scan downloads about 7 MB.
- The automatic tests scan a clean, made-up receipt image; real receipts haven't been tested.
- "Already recorded that day" is per item and day: milk from a trip and milk from another
  store's receipt on the same day count as one purchase. The app doesn't know your time zone,
  so a trip check-off late one evening and a receipt dated the next day may also count once.
- While the aisle panel is open, the "Got …" message briefly covers the "Shopping at" header.
- Undo after Finish trip works for 15 minutes only. Undo needs JavaScript: without it, the
  action still works but no Undo button is shown.
- On very small phones (320 px wide) the add bar, "Add to trip too" and the tabs take about 40%
  of the Pantry screen, and the aisle panel leaves little of the list visible. (Layout is being
  redesigned separately.)
- The Trip page re-works the walking route on every update: fine for a real store, but about
  1 second with 300 aisles/sections and 3 seconds with 500.
- "Probably running low?" needs two purchases on different days before it says anything, and
  uses UTC calendar days (a late-evening purchase in the US may count as the next day).
- The walking route learns from the order you **tap** items, which is only your walking order
  if you check things off as you go. It learns only from items with a confirmed spot.
- Typed aisle numbers must be plain numbers ("12" or "aisle 12"); "-5" or "5.5" are refused.
- Location only works on HTTPS pages or on the computer running the app (see "On your phone").
- The store search is only as good as OpenStreetMap: unnamed shops are skipped, and a shop
  missing from the map has to be added by hand.
- Your exact coordinates are sent to the Overpass service for the search (never saved here).
- "Recent" means recently *chosen*: a store picked by mistake shows there until five others
  push it out.
- Chain names are matched ignoring case, apostrophes and hyphens ("ShopRite" = "Shop-Rite"),
  but not spaces: "Shop Rite" counts as a different chain.
- A store typed in by hand stays separate from a map store with the same name.
- If adding a store by hand fails (e.g. a blank name), the picker is redrawn and any
  "Near you" results disappear until you search again.
- A staple you've already checked off on the current trip shows **✓ Bought** in Pantry until you
  finish the trip (you can't add the same item to one trip twice).
- Tailwind and HTMX load from CDNs, so the app needs an internet connection, and JavaScript, to
  look right. (Every action still works without JavaScript, just unstyled.)
- Tested in Chromium's phone emulation, not yet on a real phone. On iPhones, how a bar fixed to
  the bottom behaves with the keyboard open needs checking on a real device.
- Screen readers may not announce every feedback message: each one is created fresh inside the
  updated list. (Connection problems use one permanent announcement area and are announced.)
