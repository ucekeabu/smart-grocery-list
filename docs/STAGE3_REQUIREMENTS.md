# Stage 3 requirements (for testers)

Read STAGE1_REQUIREMENTS.md and STAGE2_REQUIREMENTS.md first: everything there must still hold.

Stage 3 scope = **Location + multi-store lookup**: browser geolocation, Overpass API integration,
Haversine distances, store deduplication, automatic store selection, favorites and recent
stores, manual store entry, store switching, location and API failure handling.

**Still out of scope (do NOT fail Stage 3 for these):** aisle learning / aisle picker /
aisle-based sorting / chain-level aisle predictions (Stage 4), smart nudges, login, HTTPS
deployment. Trip stays grouped by category.

## Starting a trip
- Trip shows the current store's name at the top with a one-tap way to change it. With no store
  chosen it shows a "Start trip" control.
- Start trip → store picker page. A small JavaScript snippet uses navigator.geolocation and
  sends the coordinates to a Flask endpoint **in a POST body (never in a URL)**.
- The server queries the OpenStreetMap Overpass API (in Python, with `requests`) for shops
  tagged supermarket, grocery, convenience, greengrocer or wholesale within ~2 km.
- Results: duplicates removed (same OSM id; same name within ~75 m = same shop mapped twice),
  distances by the Haversine formula, sorted nearest first. Unnamed shops are skipped.
- Automatic selection only when it's clear: location accuracy ≤ 100 m, nearest store
  ≤ 200 m away, and the second store at least max(100 m, accuracy) further. Otherwise ask.
  (The 200 m rule is a deliberate addition so starting a trip from home doesn't auto-pick.)

## Store picker
- Order: Favorites, Recent (last 5 visited, non-favorites), Near you, Add a store (manual).
- The same physical location is never listed twice (a nearby result that is already a
  favorite/recent store is not repeated).
- One tap on a store chooses it for the active trip (creating the trip if needed).
- Favorites can be toggled. Manual store: name required, chain and address optional; the same
  name+address again reuses the existing store.

## Location rules
- Every physical location is its own Store row (OSM id unique). Chain names are normalized into
  chain_key ("ShopRite"/"Shoprite"/"Shop-Rite" → "shoprite"); independent stores have no chain.
- Switching stores mid-trip keeps all items and all purchase history; purchases already made
  keep the store they were checked off at; later check-offs use the new store.

## Failure handling
- Location permission denied, unavailable, timeout, insecure (http) page, unsupported browser →
  friendly message + the manual picker still usable.
- No nearby stores → message; favorites, recent and manual entry still shown.
- Overpass down, slow (timeout ~12 s), non-JSON, wrong shape, or malformed elements → friendly
  message, never a crash or stack trace; bad elements skipped individually.
- Nearby results cached briefly in memory (10 min, keyed by coordinates rounded to ~110 m).
- My GPS coordinates are never stored in the database or logs. (Store coordinates from the map
  are fine to store.)

## Testing notes
- tests/conftest.py blocks real Overpass calls in every test (autouse) and offers a
  `fake_overpass` fixture and an `overpass_shop(...)` helper.
- Playwright can fake location with `browser.new_context(geolocation=..., permissions=["geolocation"])`,
  and denial by not granting the permission. The live_server runs in the same process, so
  `fake_overpass` also affects it.
