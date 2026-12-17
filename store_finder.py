"""Finding grocery stores near a location, using OpenStreetMap.

This file is the only place that talks to the internet. Keeping it
separate means:
- tests can replace `fetch_overpass_elements` with a fake, so they never
  depend on a real web service;
- services.py stays about MY data (my stores, my trips).

Privacy: the coordinates passed in here are used for one lookup and then
forgotten. They are never saved to the database or written to a log.
The short-term cache only remembers ROUNDED coordinates (about 110 m),
in memory, for a few minutes.

Overpass API docs: https://wiki.openstreetmap.org/wiki/Overpass_API
"""

import math
import os
import threading
import time

import requests

from text_cleaning import tidy_text

OVERPASS_URL = os.environ.get("OVERPASS_URL", "https://overpass-api.de/api/interpreter")

SEARCH_RADIUS_METERS = 2000

# The kinds of OpenStreetMap shops that sell food. ("shop=*" tag values.)
FOOD_SHOP_TYPES = ["supermarket", "grocery", "convenience", "greengrocer", "wholesale"]

# Never wait longer than this for Overpass. In a store with bad signal,
# showing the manual picker quickly beats a spinner that never ends.
REQUEST_TIMEOUT_SECONDS = 12

# Rules for picking a store automatically (otherwise the app asks):
# - my location must be at least this precise,
MAX_ACCURACY_FOR_AUTO_SELECT_METERS = 100
# - I must be about AT the nearest store (starting a trip from home
#   shouldn't silently pick whatever store happens to be closest),
MAX_DISTANCE_FOR_AUTO_SELECT_METERS = 200
# - and the second-nearest store must be clearly further away.
MIN_GAP_TO_NEXT_STORE_METERS = 100

# Two results with the same name this close together are the same store
# mapped twice (e.g. once as a point and once as the building outline).
SAME_STORE_DISTANCE_METERS = 75

CACHE_SECONDS = 10 * 60
CACHE_MAX_ENTRIES = 50
_cache = {}  # {(rounded_lat, rounded_lon): (time_saved, [store dicts])}

# Overpass asks apps to identify themselves. A generic name is enough.
REQUEST_HEADERS = {"User-Agent": "grocery-list-app/1.0 (personal shopping list)"}

# One shared connection for all Overpass searches. (It also lets tests
# block exactly this connection without touching any other web requests.)
http_session = requests.Session()


class StoreLookupError(Exception):
    """The store search failed for a reason we can explain to the user."""


# ---------------------------------------------------------------------------
# Distances
# ---------------------------------------------------------------------------


def haversine_meters(lat1, lon1, lat2, lon2):
    """Distance in meters between two points on Earth, "as the crow flies".

    The Haversine formula treats Earth as a sphere, which is accurate to
    well under 1% — plenty for "which store is nearest".
    """
    earth_radius_meters = 6_371_000
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    # min(1.0, ...): rounding can push `a` a hair above 1 for opposite
    # points on the globe, and asin() refuses anything above 1.
    return 2 * earth_radius_meters * math.asin(math.sqrt(min(1.0, a)))


def format_distance(meters):
    """Human-friendly distance: "80 m", "950 m", "1.4 km"."""
    # Round to 10 m: GPS isn't more precise than that anyway.
    rounded = int(round(meters, -1))
    if rounded < 1000:
        return f"{rounded} m"
    # 995 m rounds to 1000, which reads better as "1.0 km".
    return f"{meters / 1000:.1f} km"


# ---------------------------------------------------------------------------
# Talking to Overpass
# ---------------------------------------------------------------------------


def build_overpass_query(latitude, longitude):
    """The Overpass QL query for food shops within SEARCH_RADIUS_METERS.

    "nwr" = nodes, ways and relations (a shop can be mapped as a point or
    as a building). "out center" gives a single point for buildings too.
    """
    shop_pattern = "|".join(FOOD_SHOP_TYPES)
    return (
        f"[out:json][timeout:{REQUEST_TIMEOUT_SECONDS}];"
        f'nwr["shop"~"^({shop_pattern})$"]'
        f"(around:{SEARCH_RADIUS_METERS},{_plain_number(latitude)},{_plain_number(longitude)});"
        "out center tags;"
    )


def _plain_number(value):
    """40.5 -> "40.5", 0.00001 -> "0.00001" (never "1e-05", which Overpass can't read)."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def fetch_overpass_elements(latitude, longitude):
    """Ask Overpass for nearby food shops. Returns its raw list of elements.

    Raises StoreLookupError (never a raw requests/JSON error) if anything
    goes wrong, so callers only have one kind of failure to handle.
    """
    query = build_overpass_query(latitude, longitude)
    try:
        response = http_session.post(
            OVERPASS_URL,
            data={"data": query},
            headers=REQUEST_HEADERS,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
    except requests.Timeout:
        raise StoreLookupError("The store search took too long.")
    except (requests.RequestException, ValueError):
        # ValueError covers a response that isn't valid JSON.
        raise StoreLookupError("The store search isn't available right now.")

    if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
        raise StoreLookupError("The store search sent back something unexpected.")
    return data["elements"]


# ---------------------------------------------------------------------------
# Turning raw results into a clean list
# ---------------------------------------------------------------------------


def parse_store(element):
    """Turn one Overpass element into a store dict, or None if unusable.

    Unusable means: no name (I couldn't recognise it in a list), or no
    valid position. Every field is checked, because the data comes from
    outside and might be missing or the wrong type.
    """
    if not isinstance(element, dict):
        return None
    tags = element.get("tags")
    if not isinstance(tags, dict):
        return None

    # tidy_text also removes invisible characters, so a "name" made only
    # of them counts as no name.
    name = tidy_text(tags.get("name")) if isinstance(tags.get("name"), str) else ""
    if not name:
        return None

    # Points have lat/lon; buildings ("way"/"relation") have a "center".
    position = element if "lat" in element else element.get("center")
    if not isinstance(position, dict):
        return None
    latitude, longitude = position.get("lat"), position.get("lon")
    if not is_valid_coordinate(latitude, longitude):
        return None

    element_type, element_id = element.get("type"), element.get("id")
    if element_type not in ("node", "way", "relation") or not _is_valid_osm_number(element_id):
        return None

    # "brand" is how OpenStreetMap marks chain stores; independent
    # stores simply don't have it.
    chain = tidy_text(tags.get("brand")) if isinstance(tags.get("brand"), str) else ""
    return {
        "osm_id": f"{element_type}/{element_id}",
        "name": name[:120],
        "chain_name": chain[:120] or None,
        "address": _format_address(tags),
        "latitude": float(latitude),
        "longitude": float(longitude),
    }


def _is_valid_osm_number(element_id):
    """OpenStreetMap ids are positive whole numbers (at most 19 digits).
    bool is a kind of int in Python (True == 1), so rule it out explicitly."""
    if isinstance(element_id, bool) or not isinstance(element_id, int):
        return False
    return 0 < element_id < 10**19


def is_valid_coordinate(latitude, longitude):
    """True for a real map position. Also used by services.py."""
    for value in (latitude, longitude):
        # bool is a kind of int in Python, so rule it out explicitly.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        # math.isfinite() rejects NaN and infinity. A huge whole number
        # (JSON allows 10**400) is too big to even check, so it's rejected too.
        try:
            if not math.isfinite(value):
                return False
        except OverflowError:
            return False
    return -90 <= latitude <= 90 and -180 <= longitude <= 180


def _format_address(tags):
    """ "12 Main St, Springfield" from OpenStreetMap address tags, or None."""
    street = " ".join(_tag_text(tags, key) for key in ("addr:housenumber", "addr:street")).strip()
    city = _tag_text(tags, "addr:city")
    address = ", ".join(part for part in (street, city) if part)
    return address[:255] or None


def _tag_text(tags, key):
    """A tag's text, or "" if it's missing or not text (e.g. a list).
    Whole numbers are allowed too, for house numbers like 12."""
    value = tags.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return tidy_text(value) if isinstance(value, str) else ""


def remove_duplicates(stores):
    """Drop stores that appear twice.

    - Same OpenStreetMap id: obviously the same.
    - Same name (ignoring case) within SAME_STORE_DISTANCE_METERS: the same
      shop mapped twice. Different branches of a chain are much further
      apart than that, so they are kept.
    """
    kept = []
    seen_ids = set()
    for store in stores:
        if store["osm_id"] in seen_ids:
            continue
        is_repeat = False
        for other in kept:
            if is_same_shop(other, store):
                is_repeat = True
        if is_repeat:
            continue
        seen_ids.add(store["osm_id"])
        kept.append(store)
    return kept


def is_same_shop(first, second):
    """Same name (ignoring case) and less than SAME_STORE_DISTANCE_METERS apart.

    Each needs "name", "latitude" and "longitude". Also used by services.py
    to spot a saved store that the map now lists under a different id.
    """
    if first["name"].casefold() != second["name"].casefold():
        return False
    if first["latitude"] is None or second["latitude"] is None:
        return False
    distance = haversine_meters(
        first["latitude"], first["longitude"], second["latitude"], second["longitude"]
    )
    return distance < SAME_STORE_DISTANCE_METERS


# ---------------------------------------------------------------------------
# The main entry point
# ---------------------------------------------------------------------------


def find_nearby_stores(latitude, longitude, now=None):
    """Nearby food stores, nearest first, each with "distance_meters".

    Raises StoreLookupError if the search failed. An empty list means the
    search worked but found nothing.
    """
    if not is_valid_coordinate(latitude, longitude):
        raise StoreLookupError("That location doesn't look right.")

    now = now if now is not None else time.monotonic()
    stores = _cached_stores(latitude, longitude, now)
    if stores is None:
        elements = fetch_overpass_elements(latitude, longitude)
        stores = []
        for element in elements:
            store = parse_store(element)
            if store is not None:
                stores.append(store)
        _save_to_cache(latitude, longitude, stores, now)

    # Distances are worked out from my exact position every time, so
    # cached results are still sorted correctly for me. Stores more than
    # 2 km from me are dropped: cached results may come from a search
    # made up to ~110 m away.
    nearby = []
    for store in stores:
        distance = haversine_meters(latitude, longitude, store["latitude"], store["longitude"])
        if distance <= SEARCH_RADIUS_METERS:
            row = dict(store)  # a copy, so the cached result isn't changed
            row["distance_meters"] = distance
            nearby.append(row)
    nearby.sort(key=lambda store: store["distance_meters"])
    # Remove duplicates AFTER sorting, so the closer copy is the one kept.
    return remove_duplicates(nearby)


def choose_store_automatically(nearby_stores, accuracy_meters):
    """The store to pick without asking, or None if I should be asked.

    `nearby_stores` must be sorted nearest first (find_nearby_stores does
    that). See the constants at the top of this file for the rules.
    """
    if not nearby_stores:
        return None
    if not is_usable_accuracy(accuracy_meters):
        return None
    if accuracy_meters > MAX_ACCURACY_FOR_AUTO_SELECT_METERS:
        return None

    nearest = nearby_stores[0]
    if nearest["distance_meters"] > MAX_DISTANCE_FOR_AUTO_SELECT_METERS:
        return None
    if len(nearby_stores) > 1:
        gap = nearby_stores[1]["distance_meters"] - nearest["distance_meters"]
        # A fuzzy location makes a small gap meaningless, so the gap must
        # also be bigger than the location's own uncertainty.
        if gap < max(MIN_GAP_TO_NEXT_STORE_METERS, accuracy_meters):
            return None
    return nearest


def is_usable_accuracy(accuracy_meters):
    """Browsers report accuracy as a number of meters, 0 or more. Anything
    else (missing, NaN, negative, infinite) means "unknown", and an unknown
    accuracy must never lead to an automatic pick."""
    if isinstance(accuracy_meters, bool) or not isinstance(accuracy_meters, (int, float)):
        return False
    return math.isfinite(accuracy_meters) and accuracy_meters >= 0


# ---------------------------------------------------------------------------
# Cache (in memory only)
# ---------------------------------------------------------------------------
#
# Each server process has its own cache. That's fine: at worst a second
# process searches once more. The lock stops two requests arriving at the
# same moment (the server handles requests in threads) from changing the
# cache at the same time.
_cache_lock = threading.Lock()


def _cache_key(latitude, longitude):
    # 3 decimal places is roughly 110 m: close enough to reuse results.
    return (round(latitude, 3), round(longitude, 3))


def _cached_stores(latitude, longitude, now):
    with _cache_lock:
        entry = _cache.get(_cache_key(latitude, longitude))
    if entry is None:
        return None
    saved_at, stores = entry
    if now - saved_at > CACHE_SECONDS:
        return None
    return stores


def _save_to_cache(latitude, longitude, stores, now):
    with _cache_lock:
        # Throw away expired entries.
        expired_keys = []
        for key, (saved_at, _) in _cache.items():
            if now - saved_at > CACHE_SECONDS:
                expired_keys.append(key)
        for key in expired_keys:
            del _cache[key]
        # Never let it grow without limit. Emptying it completely is simpler
        # than finding the oldest entry, and 50 searches is plenty for one person.
        if len(_cache) >= CACHE_MAX_ENTRIES:
            _cache.clear()
        _cache[_cache_key(latitude, longitude)] = (now, stores)


def clear_cache():
    """Forget all cached searches (used by tests)."""
    with _cache_lock:
        _cache.clear()
