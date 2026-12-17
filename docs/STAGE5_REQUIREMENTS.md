# Stage 5 requirements (for testers)

Read STAGE1–4_REQUIREMENTS.md first: everything there must still hold.

Stage 5 scope = **Smart nudges, production security, final integration, deployment docs.**
This is the last stage, so the complete workflow must work end to end.

## Smart nudges: "Probably running low?"
Code: `services.purchase_days_by_item`, `average_days_between`, `restock_estimate`,
`get_restock_suggestions`; shown at the top of Pantry (`templates/partials/pantry_content.html`).

- For each **staple**: take its purchase dates (`PurchaseHistory.purchased_at`), as UTC calendar
  days; several purchases on one day count as ONE day; sort them.
- Gaps = days between consecutive purchase days; usual interval = their plain average.
- Due when days since the last purchase day ≥ the usual interval (today in UTC).
- Edge cases, all required by the spec:
  - no purchase history → no suggestion; only one purchase day (even with several purchases that
    day) → no suggestion;
  - items already on the active trip (to buy OR already checked off) → not suggested;
  - one-off items (`is_staple=False`) → never suggested;
  - undone check-offs → don't count (undo deletes the purchase record);
  - a purchase dated after today → days since is negative → not due, no crash.
- Order: most overdue relative to its own interval first (days since ÷ usual interval), ties
  by name (case-insensitive).
- Display: section titled exactly **"Probably running low?"**, hidden when empty. Each row: name,
  "Usually every N days · last bought M days ago" (whole numbers, singular "day" for 1), and a
  one-tap **Add to trip** button (accessible name "Add <name> to trip", ≥ 44×44). It posts to the
  existing running-low route: the item goes on the trip, the suggestion disappears, the Pantry
  row shows "On trip". Double taps must not duplicate anything.
- Wording makes clear it is an estimate ("Probably", "Based on how often you usually buy these").
- No ML or statistics libraries.
- `python seed.py --sample-history`: adds 3 made-up purchases each for Milk (every 7 days, last 9
  days ago), Coffee (14, 20) and Eggs (10, 4), ONLY if the database has no purchase history at
  all; running it again adds nothing. Plain `python seed.py` never adds purchases.

## Login (simple, single user)
Code: `app.py` (`require_login`, `login`, `logout`, `safe_next_page`, `password_fingerprint`),
`templates/login.html`.

- `APP_PASSWORD` (env / `.env`). Empty → no login at all (local use). Set → every page and
  action needs login, except `/login` and static files.
- Not logged in: normal GET → 302 to `/login?next=<that page>`; HTMX request or POST → no data
  change; HTMX gets 401 with `HX-Redirect: /login` (without next).
- Wrong password → 401, "That password isn't right.", ~1 s delay (`WRONG_PASSWORD_DELAY_SECONDS`;
  tests may monkeypatch it to 0). Right password → redirect to `next` if it is a path on this
  site, otherwise Pantry. `next` must never send the user to another site (`//evil`, `/\evil`,
  `https://…`, `javascript:` …).
- Login form has CSRF protection. Password compared with `hmac.compare_digest`.
- Logged in for 90 days (permanent session). **Log out** button (POST, CSRF) at the bottom of
  Pantry, only shown when a password is set; after logout, pages need login again.
- Changing `APP_PASSWORD` logs out existing sessions (cookie holds an HMAC fingerprint).
- Tests: `create_app(test_config)` starts with NO password unless test_config sets APP_PASSWORD.

## Production settings (`APP_ENV=production`)
- Refuses to start without SECRET_KEY ≥ 32 chars (not a placeholder) and APP_PASSWORD ≥ 12 chars.
  (When test_config is passed WITHOUT APP_PASSWORD, the password check is skipped so a
  developer's APP_ENV=production can't break tests.)
- Debug never on. Session cookie Secure, HttpOnly, SameSite=Lax.
- Every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: same-origin`, `Permissions-Policy: geolocation=(self), camera=(), microphone=()`.
  Production adds `Strict-Transport-Security`. With a password set, non-static responses send
  `Cache-Control: no-store`.
- Errors never show tracebacks; `.env` loaded from the project folder (`app.py`'s folder).

## Data safety
- SQLite data survives app restarts (file in `instance/`, or `DATABASE_URL`).
- README has backup/restore (sqlite3 `.backup`), and PythonAnywhere deployment steps.

## Final integration workflow (UI tester, 390×844)
Add staple → Mark running low → Start Trip → Select store → Check off item → Assign aisle →
Finish Trip → Verify Pantry and purchase history. Plus: nudge appears for an overdue staple
(use controlled purchase dates), one tap adds it to Trip, login/logout flow, everything from
earlier stages still fine at 390×844 and 320×568.

## Out of scope
Real deployment (testers can't create hosting accounts), real phones, the live Overpass API.
