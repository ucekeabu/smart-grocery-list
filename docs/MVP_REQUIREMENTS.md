# MVP requirements (for independent testers)

Project: Smart Grocery List, in the `grocery-app` folder.
Flask + SQLite (Flask-SQLAlchemy) + Jinja/HTMX + Tailwind CDN, pytest, Playwright.
The owner is learning Python: code must stay beginner-readable, with business logic in
`services.py` (or the pure modules `route_order.py`, `restock.py`, `receipts.py`), not in routes.

Stages 1–5 were already built and tested (see `README.md`, `docs/STAGE5_REQUIREMENTS.md`).
This round adds the MVP scope below. Check these against the code and the running app.

## 1. Fixes from the earlier "swarm" test
- Data integrity with two phones at once: check-off vs finish, undo vs finish, check-off vs
  remove, simultaneous Running low / add, stale aisle panel saving to a different store,
  favourite toggles from stale pages, a trip left open (Finish never tapped) locking staples,
  wrong auto-picked store (Change → Find stores must show the list, not auto-pick again).
- Feedback when a tap can't reach the server; no double actions from taps on a stale screen.
- Accessibility: focus after updates, focus not hidden behind fixed bars, Escape closes panels,
  contrast of inputs/★, named buttons, autocomplete reachable by keyboard, login error marked.
- Install/deploy/backup docs: Python 3.11+, tests unaffected by a production `.env`, backups
  never committed or uploaded, correct restore paths, production-over-http explained.

## 2. Approved behaviour changes
- Walking order learned from RELATIVE order in trips; incomplete trips must not distort the
  whole store order.
- Pantry: optional "Add to trip too" when adding a staple (default off).
- Compact, less disruptive aisle panel.
- Undo for destructive actions (remove from trip, remove from pantry, finish trip).
- Finish trip easy to reach.
- Dismiss/postpone ("Not yet") restocking suggestions.

## 3. Adaptive route ordering (primary feature 1)
- Learns store-specific order from previous trips, robust to incomplete/unusual trips;
  handles conflicting observations and observation frequency (recency).
- Reproducible benchmark comparing unordered, static aisle sort, adaptive
  (`benchmarks/route_benchmark.py`). Must NOT invent physical distances or claim shortest-path
  optimisation; synthetic layouts must be clearly labelled.
- Modular, readable, independently testable (`route_order.py`).

## 4. Predictive restocking (primary feature 2)
- Compare mean, median and weighted moving average of intervals with chronological testing
  (no future information), MAE in days (`benchmarks/restock_benchmark.py`, `restock.py`).
- Handle unusual intervals, limited history, same-day repeats, habit changes.
- Default chosen from the results; limitations documented.

## 5. Stage 6 receipt scanner (limited scope)
- Tesseract.js in the browser; the photo is never uploaded.
- Extract product names and dates where possible; user reviews/corrects before saving.
- Match to existing pantry entries using GENERIC names (optional brand/variant kept
  separately); original receipt wording retained; confirmed canonical names used for
  restocking and aisles; corrections remembered; no product catalogue/barcode database.
- No duplicate purchase records: same receipt twice, and purchases already recorded on a trip.
- Confirmed purchases saved to history; frequently bought products identified and fed into
  restocking; suggested for the next trip; automatic addition optional and OFF by default.

## 6. UI boundaries
No visual redesign; only changes needed for function, accessibility, usability. Same stack.

## 7. Documentation
`ALGORITHMS.md` explains the three algorithms, why chosen, complexity, limitations, benchmark
results, source files, and small hand-reproducible examples. README must be accurate.

## Rules for testers
- Never touch `instance/grocery.db`, `backups/`, or `.env`. Use the pytest fixtures in
  `tests/conftest.py` (temporary databases). Mock external APIs (Overpass is blocked in tests).
- Do not edit application code. Write new tests only in the file named in your brief.
- Do not commit, push, or change git branches.
- Never fabricate results. Report what you ran and what happened.
