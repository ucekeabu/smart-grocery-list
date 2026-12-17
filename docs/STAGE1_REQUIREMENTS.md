# Stage 1 requirements (for testers)

Project: a single-user, mobile-first grocery list web app. Flask + Flask-SQLAlchemy (SQLite) + Jinja + HTMX + Tailwind (CDN). Code is meant to be readable by someone learning Python. Business logic lives in `services.py`, models in `models.py`, routes in `app.py`.

Stage 1 scope = **models + Pantry/Trip restock loop**: schema and relationships, Flask setup, sample data (`seed.py`), basic Pantry UI, adding staples and one-off items, "Running low", basic Trip checklist, check-off and undo, purchase history, duplicate prevention, basic trip completion.

**Out of scope for Stage 1 (do NOT fail it for these):** geolocation, Overpass API, store picking/switching, aisle learning/picker/sorting, automatic category guessing (new items default to "Other"), smart nudges, autocomplete, progress bar, sticky headers, fixed bottom input bar, password login. AisleMapping/SectionOrder tables exist but are intentionally unused.

## Pantry
- Permanent list of staples. Add, edit (name, category), remove.
- Each staple has a "Running low" button that adds it to the active Trip.
- Clearly show when a staple is already on the Trip. No duplicate trip entries.
- I should never need to retype a staple.

## Trip
- Checklist for the current run. Only one active trip at a time.
- Checking off a staple records a purchase (date + store if known) and makes it available again in Pantry.
- Checked items stay visible at the bottom of the active trip until the trip is finished.
- One-off items disappear from active lists after the trip is finished but keep purchase history (and remain as Item rows, for future autocomplete).
- Accidental check-offs can be undone without leaving an incorrect purchase record.
- Unchecked items can be removed from the trip.

## Finish trip
- Marks the trip completed, clears it from the active interface, preserves purchase history.
- Repeated finish requests must not complete the same trip twice or crash.
- If unchecked items remain, offer to carry them into the next trip.
- Finishing an empty trip must not crash or create purchase records.

## Adding items
- Toggle "Staple" vs "Just this once".
- From Pantry: staple → saved to Pantry only; one-off → goes on Trip.
- From Trip: staple → saved to Pantry AND put on Trip; one-off → Trip only.
- Never create duplicates. "Milk", "milk" and " Milk " are the same item; keep the original display name.
- Validation (server-side, not just HTML): reject empty/whitespace-only, max 100 characters, trim whitespace, support Unicode/international names and emoji, friendly messages.

## Data rules
- Foreign keys and relationships; DB constraints prevent duplicate items (normalized name).
- Status changes, not moving rows between tables.
- Preserve purchase history when items leave active lists.
- Accidental double-tapping must never create two purchase records.
- Transactions where related changes must succeed together.
- Seed: 10 sample staples, 3 fictional stores (two locations of one chain with different aisle mappings, one independent store without numbered aisles). Seeding twice must not duplicate anything.

## Security / reliability
- CSRF protection on state-changing requests (HTMX sends header X-CSRFToken).
- Jinja escaping (no HTML injection). No stack traces shown to users. Debug off by default.
- Secrets from environment variables.

## UI
- Mobile-first, usable at 390×844. Tap targets ≥ 44×44 px. No horizontal scrolling. Text + icons, not colour alone. HTMX updates part of the page without a full reload. Bottom navigation between Pantry and Trip.
