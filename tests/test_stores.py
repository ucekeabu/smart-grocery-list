"""Stage 3 tests: finding stores, choosing stores, and the store picker.

Three parts:
1. store_finder.py (distances, the Overpass request, parsing, de-duplicating,
   caching, automatic choice). The network is never used: either
   `store_finder.http_session.post` is replaced with a fake, or the whole
   search is replaced with the `fake_overpass` fixture from conftest.py.
2. services.py (saving stores, choosing a store for the trip, picker lists).
3. The Flask routes for /stores.

Every test uses the temporary database from conftest.py.
"""

import logging
import math
from datetime import datetime, timedelta

import pytest
import requests
from sqlalchemy.exc import IntegrityError

import services
import store_finder
from conftest import overpass_shop
from models import TRIP_ACTIVE, PurchaseHistory, Store, Trip, TripItem, db
from store_finder import StoreLookupError

# A made-up "my location" used throughout. Digits chosen so they are easy
# to search for in the database, the cache and the logs.
MY_LAT = 40.712345
MY_LON = -74.006789

# One meter, in degrees of latitude (Earth radius 6,371 km).
ONE_METER_IN_DEGREES = 1 / 111_194.93


def north_of(latitude, meters):
    """A latitude `meters` north of `latitude`."""
    return latitude + meters * ONE_METER_IN_DEGREES


def fresh():
    """Forget cached objects so the next query reads the real database."""
    db.session.expire_all()


def store_count():
    fresh()
    return Store.query.count()


def nearby_result(osm_id, name, distance_meters, latitude=40.0, longitude=-74.0):
    """A dict shaped like a find_nearby_stores() result."""
    return {
        "osm_id": osm_id,
        "name": name,
        "chain_name": None,
        "address": None,
        "latitude": latitude,
        "longitude": longitude,
        "distance_meters": distance_meters,
    }


# ===========================================================================
# 1. store_finder.py
# ===========================================================================


class TestHaversine:
    def test_same_point_is_zero(self):
        assert store_finder.haversine_meters(MY_LAT, MY_LON, MY_LAT, MY_LON) == 0

    def test_one_degree_of_latitude(self):
        # 2 * pi * 6,371,000 / 360 = 111,194.93 m
        distance = store_finder.haversine_meters(0, 0, 1, 0)
        assert distance == pytest.approx(111_194.93, rel=1e-6)

    def test_one_degree_of_longitude_at_equator(self):
        assert store_finder.haversine_meters(0, 0, 0, 1) == pytest.approx(111_194.93, rel=1e-6)

    def test_london_to_paris(self):
        # Real-world distance is about 343.5 km.
        distance = store_finder.haversine_meters(51.5074, -0.1278, 48.8566, 2.3522)
        assert distance == pytest.approx(343_500, rel=0.01)

    def test_antipodal_points_are_half_the_earth_apart(self):
        half_circumference = math.pi * 6_371_000
        assert store_finder.haversine_meters(0, 0, 0, 180) == pytest.approx(half_circumference)
        assert store_finder.haversine_meters(90, 0, -90, 0) == pytest.approx(half_circumference)

    def test_nearly_antipodal_does_not_crash(self):
        distance = store_finder.haversine_meters(10, 20, -10.000001, -160.000001)
        assert distance == pytest.approx(math.pi * 6_371_000, rel=1e-6)

    def test_crossing_the_date_line_is_short(self):
        assert store_finder.haversine_meters(0, 179.9999, 0, -179.9999) < 30

    def test_symmetric(self):
        there = store_finder.haversine_meters(MY_LAT, MY_LON, 40.75, -73.99)
        back = store_finder.haversine_meters(40.75, -73.99, MY_LAT, MY_LON)
        assert there == pytest.approx(back)


class TestFormatDistance:
    @pytest.mark.parametrize(
        "meters, expected",
        [
            (0, "0 m"),
            (4, "0 m"),
            (83, "80 m"),
            (950, "950 m"),
            (1000, "1.0 km"),
            (1449, "1.4 km"),
            (1960, "2.0 km"),
            (12_345, "12.3 km"),
        ],
    )
    def test_values(self, meters, expected):
        assert store_finder.format_distance(meters) == expected


class TestBuildOverpassQuery:
    def test_includes_all_five_shop_types(self):
        query = store_finder.build_overpass_query(MY_LAT, MY_LON)
        for shop_type in ["supermarket", "grocery", "convenience", "greengrocer", "wholesale"]:
            assert shop_type in query

    def test_shop_types_are_matched_exactly(self):
        # "^(...)$" stops e.g. "supermarket_cafe" matching.
        query = store_finder.build_overpass_query(MY_LAT, MY_LON)
        assert '"^(supermarket|grocery|convenience|greengrocer|wholesale)$"' in query

    def test_radius_and_coordinates(self):
        query = store_finder.build_overpass_query(40.5, -74.25)
        assert "(around:2000,40.5,-74.25)" in query

    def test_json_output_with_centers_and_server_timeout(self):
        query = store_finder.build_overpass_query(40.5, -74.25)
        assert query.startswith("[out:json][timeout:12];")
        assert "nwr[" in query  # nodes, ways and relations
        assert "out center" in query


# ---------------------------------------------------------------------------
# fetch_overpass_elements, with the HTTP connection replaced by a fake
# ---------------------------------------------------------------------------


def make_response(status_code=200, body=b'{"elements": []}'):
    """A real requests.Response object holding the given status and body."""
    response = requests.Response()
    response.status_code = status_code
    response._content = body
    response.url = store_finder.OVERPASS_URL
    return response


@pytest.fixture
def fake_post(monkeypatch):
    """Replace http_session.post. Call with a Response or an exception.

    Returns a list recording (url, kwargs) for each call.
    """
    calls = []

    def install(response_or_error):
        def post(url, **kwargs):
            calls.append((url, kwargs))
            if isinstance(response_or_error, BaseException):
                raise response_or_error
            return response_or_error

        monkeypatch.setattr(store_finder.http_session, "post", post)
        return calls

    return install


class TestFetchOverpassElements:
    def test_success_returns_elements(self, fake_post):
        fake_post(make_response(body=b'{"elements": [{"type": "node", "id": 1}]}'))
        assert store_finder.fetch_overpass_elements(MY_LAT, MY_LON) == [{"type": "node", "id": 1}]

    def test_sends_timeout_query_and_user_agent(self, fake_post):
        calls = fake_post(make_response())
        store_finder.fetch_overpass_elements(MY_LAT, MY_LON)
        assert len(calls) == 1
        url, kwargs = calls[0]
        assert kwargs["timeout"] == 12
        assert kwargs["data"]["data"] == store_finder.build_overpass_query(MY_LAT, MY_LON)
        assert "User-Agent" in kwargs["headers"]
        # The location goes in the POST body, not in the URL.
        assert str(MY_LAT) not in url and str(MY_LON) not in url

    @pytest.mark.parametrize(
        "error",
        [
            requests.Timeout("slow"),
            requests.ConnectTimeout("slow to connect"),
            requests.ReadTimeout("slow to answer"),
            requests.ConnectionError("no network"),
            requests.exceptions.SSLError("bad certificate"),
            requests.exceptions.TooManyRedirects("loop"),
            requests.RequestException("something else"),
        ],
    )
    def test_network_errors_become_store_lookup_error(self, fake_post, error):
        fake_post(error)
        with pytest.raises(StoreLookupError):
            store_finder.fetch_overpass_elements(MY_LAT, MY_LON)

    def test_timeout_message_mentions_too_long(self, fake_post):
        fake_post(requests.Timeout("slow"))
        with pytest.raises(StoreLookupError, match="too long"):
            store_finder.fetch_overpass_elements(MY_LAT, MY_LON)

    @pytest.mark.parametrize("status", [400, 429, 500, 502, 503, 504])
    def test_http_error_statuses(self, fake_post, status):
        # Even with a valid-looking JSON body, an error status is a failure.
        fake_post(make_response(status_code=status, body=b'{"elements": []}'))
        with pytest.raises(StoreLookupError):
            store_finder.fetch_overpass_elements(MY_LAT, MY_LON)

    @pytest.mark.parametrize(
        "body", [b"<html>Server busy</html>", b"", b"{not json", b"\xff\xfe\x00garbage"]
    )
    def test_non_json(self, fake_post, body):
        fake_post(make_response(body=body))
        with pytest.raises(StoreLookupError):
            store_finder.fetch_overpass_elements(MY_LAT, MY_LON)

    @pytest.mark.parametrize(
        "body",
        [
            b"[]",
            b"[1, 2]",
            b"null",
            b"42",
            b'"elements"',
            b"{}",
            b'{"remark": "runtime error"}',
            b'{"elements": null}',
            b'{"elements": "lots"}',
            b'{"elements": {"type": "node"}}',
        ],
    )
    def test_wrong_shape(self, fake_post, body):
        fake_post(make_response(body=body))
        with pytest.raises(StoreLookupError):
            store_finder.fetch_overpass_elements(MY_LAT, MY_LON)

    def test_empty_elements_list_is_not_an_error(self, fake_post):
        fake_post(make_response(body=b'{"elements": []}'))
        assert store_finder.fetch_overpass_elements(MY_LAT, MY_LON) == []


# ---------------------------------------------------------------------------
# parse_store
# ---------------------------------------------------------------------------


class TestParseStore:
    def test_node(self):
        store = store_finder.parse_store(overpass_shop("node", 11, "FreshWay", 40.1, -74.2))
        assert store == {
            "osm_id": "node/11",
            "name": "FreshWay",
            "chain_name": None,
            "address": None,
            "latitude": 40.1,
            "longitude": -74.2,
        }

    def test_way_uses_center(self):
        store = store_finder.parse_store(overpass_shop("way", 22, "Big Mart", 40.3, -74.4))
        assert store["osm_id"] == "way/22"
        assert (store["latitude"], store["longitude"]) == (40.3, -74.4)

    def test_relation_uses_center(self):
        store = store_finder.parse_store(overpass_shop("relation", 33, "Mall Grocer", 1, 2))
        assert store["osm_id"] == "relation/33"
        assert (store["latitude"], store["longitude"]) == (1.0, 2.0)
        assert isinstance(store["latitude"], float)

    def test_way_without_center_is_skipped(self):
        element = {"type": "way", "id": 1, "tags": {"name": "X"}}
        assert store_finder.parse_store(element) is None

    @pytest.mark.parametrize("name", [None, "", "   ", "\n\t", 123, ["A"], {"x": 1}])
    def test_missing_or_blank_name_is_skipped(self, name):
        element = overpass_shop("node", 1, "placeholder", 40, -74)
        element["tags"]["name"] = name
        assert store_finder.parse_store(element) is None

    def test_name_key_missing_is_skipped(self):
        element = overpass_shop("node", 1, "placeholder", 40, -74)
        del element["tags"]["name"]
        assert store_finder.parse_store(element) is None

    def test_name_whitespace_is_tidied(self):
        store = store_finder.parse_store(overpass_shop("node", 1, "  Fresh   Way \n", 40, -74))
        assert store["name"] == "Fresh Way"

    def test_very_long_name_is_cut_to_120(self):
        store = store_finder.parse_store(overpass_shop("node", 1, "A" * 500, 40, -74))
        assert len(store["name"]) == 120

    @pytest.mark.parametrize(
        "latitude, longitude",
        [
            ("40.0", -74.0),
            (40.0, None),
            (None, None),
            (float("nan"), -74.0),
            (40.0, float("inf")),
            (float("-inf"), -74.0),
            (90.0001, -74.0),
            (-91, -74.0),
            (40.0, 180.5),
            (40.0, -181),
            (True, -74.0),
            (40.0, False),
            ([40], -74.0),
        ],
    )
    def test_bad_coordinates_are_skipped(self, latitude, longitude):
        assert store_finder.parse_store(overpass_shop("node", 1, "X", latitude, longitude)) is None
        assert store_finder.parse_store(overpass_shop("way", 1, "X", latitude, longitude)) is None

    @pytest.mark.parametrize("latitude, longitude", [(90, 180), (-90, -180), (0, 0)])
    def test_edge_coordinates_are_allowed(self, latitude, longitude):
        assert store_finder.parse_store(overpass_shop("node", 1, "X", latitude, longitude)) is not None

    @pytest.mark.parametrize("center", [None, "40,-74", [40, -74], 5])
    def test_bad_center_is_skipped(self, center):
        element = {"type": "way", "id": 1, "tags": {"name": "X"}, "center": center}
        assert store_finder.parse_store(element) is None

    @pytest.mark.parametrize("element_type", [None, "area", "Node", "", 1])
    def test_bad_type_is_skipped(self, element_type):
        element = overpass_shop("node", 1, "X", 40, -74)
        element["type"] = element_type
        assert store_finder.parse_store(element) is None

    @pytest.mark.parametrize("element_id", [None, "1", 1.5, [1]])
    def test_bad_id_is_skipped(self, element_id):
        element = overpass_shop("node", 1, "X", 40, -74)
        element["id"] = element_id
        assert store_finder.parse_store(element) is None

    def test_boolean_id_is_skipped(self):
        # Malformed elements must be skipped (STAGE3 "Failure handling").
        # True is not an OpenStreetMap id; the code already rejects bools
        # for coordinates, but not here, giving the osm_id "node/True".
        element = overpass_shop("node", 1, "X", 40, -74)
        element["id"] = True
        assert store_finder.parse_store(element) is None

    @pytest.mark.parametrize("element", [None, "node", 5, [], ["node", 1], 3.2, True])
    def test_non_dict_junk_is_skipped(self, element):
        assert store_finder.parse_store(element) is None

    @pytest.mark.parametrize("tags", [None, "name=X", [], 5])
    def test_bad_tags_are_skipped(self, tags):
        element = overpass_shop("node", 1, "X", 40, -74)
        element["tags"] = tags
        assert store_finder.parse_store(element) is None

    def test_brand_becomes_chain_name(self):
        store = store_finder.parse_store(overpass_shop("node", 1, "ShopRite of X", 40, -74, brand=" Shop  Rite "))
        assert store["chain_name"] == "Shop Rite"

    @pytest.mark.parametrize("brand", ["", "   ", 7, None, ["ShopRite"]])
    def test_unusable_brand_means_independent(self, brand):
        store = store_finder.parse_store(overpass_shop("node", 1, "X", 40, -74, brand=brand))
        assert store["chain_name"] is None

    def test_full_address(self):
        element = overpass_shop(
            "node", 1, "X", 40, -74,
            **{"addr:housenumber": "12", "addr:street": "Main St", "addr:city": "Springfield"},
        )
        assert store_finder.parse_store(element)["address"] == "12 Main St, Springfield"

    def test_street_without_number(self):
        element = overpass_shop("node", 1, "X", 40, -74, **{"addr:street": "Main St"})
        assert store_finder.parse_store(element)["address"] == "Main St"

    def test_city_only(self):
        element = overpass_shop("node", 1, "X", 40, -74, **{"addr:city": "Springfield"})
        assert store_finder.parse_store(element)["address"] == "Springfield"

    def test_no_address_tags(self):
        assert store_finder.parse_store(overpass_shop("node", 1, "X", 40, -74))["address"] is None

    def test_blank_address_tags_mean_no_address(self):
        element = overpass_shop("node", 1, "X", 40, -74, **{"addr:street": "  ", "addr:city": ""})
        assert store_finder.parse_store(element)["address"] is None

    def test_numeric_house_number_does_not_crash(self):
        element = overpass_shop("node", 1, "X", 40, -74, **{"addr:housenumber": 12, "addr:street": "Main St"})
        assert store_finder.parse_store(element)["address"] == "12 Main St"


# ---------------------------------------------------------------------------
# remove_duplicates
# ---------------------------------------------------------------------------


class TestRemoveDuplicates:
    def test_same_osm_id_kept_once(self):
        first = nearby_result("node/1", "A", 10)
        second = nearby_result("node/1", "A renamed", 10, latitude=41.0)
        assert store_finder.remove_duplicates([first, second]) == [first]

    def test_same_name_within_75_m_is_one_store(self):
        point = nearby_result("node/1", "FreshWay", 10, latitude=40.0)
        building = nearby_result("way/2", "freshway", 50, latitude=north_of(40.0, 60))
        assert store_finder.remove_duplicates([point, building]) == [point]

    def test_same_name_just_over_75_m_is_kept(self):
        point = nearby_result("node/1", "FreshWay", 10, latitude=40.0)
        other = nearby_result("way/2", "FreshWay", 50, latitude=north_of(40.0, 80))
        assert len(store_finder.remove_duplicates([point, other])) == 2

    def test_different_branches_of_a_chain_are_kept(self):
        here = nearby_result("node/1", "ShopRite", 100, latitude=40.0)
        there = nearby_result("node/2", "ShopRite", 1500, latitude=north_of(40.0, 1400))
        assert len(store_finder.remove_duplicates([here, there])) == 2

    def test_different_names_at_same_spot_are_kept(self):
        one = nearby_result("node/1", "Bakery Market", 10)
        two = nearby_result("node/2", "Corner Deli", 10)
        assert len(store_finder.remove_duplicates([one, two])) == 2

    def test_empty(self):
        assert store_finder.remove_duplicates([]) == []

    def test_find_nearby_keeps_the_nearer_copy(self, fake_overpass):
        # The far copy comes FIRST from Overpass; after sorting by distance
        # the nearer one must be the one kept.
        far_copy = overpass_shop("way", 2, "FreshWay", north_of(MY_LAT, 70), MY_LON)
        near_copy = overpass_shop("node", 1, "FreshWay", north_of(MY_LAT, 20), MY_LON)
        fake_overpass([far_copy, near_copy])
        stores = store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0)
        assert [store["osm_id"] for store in stores] == ["node/1"]


# ---------------------------------------------------------------------------
# find_nearby_stores and its cache
# ---------------------------------------------------------------------------


def three_shops():
    return [
        overpass_shop("node", 3, "Far Mart", north_of(MY_LAT, 1500), MY_LON),
        overpass_shop("node", 1, "Near Mart", north_of(MY_LAT, 100), MY_LON),
        overpass_shop("way", 2, "Middle Mart", north_of(MY_LAT, 700), MY_LON),
    ]


class TestFindNearbyStores:
    def test_sorted_nearest_first_with_distances(self, fake_overpass):
        fake_overpass(three_shops())
        stores = store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0)
        assert [store["name"] for store in stores] == ["Near Mart", "Middle Mart", "Far Mart"]
        assert [round(store["distance_meters"]) for store in stores] == [100, 700, 1500]

    def test_bad_elements_skipped_individually(self, fake_overpass):
        fake_overpass([None, "junk", {"type": "node"}, overpass_shop("node", 9, "", 1, 1)] + three_shops())
        stores = store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0)
        assert len(stores) == 3

    def test_nothing_found(self, fake_overpass):
        fake_overpass([])
        assert store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0) == []

    @pytest.mark.parametrize(
        "latitude, longitude",
        [(91, 0), (0, 181), (float("nan"), 0), (0, float("inf")), ("40", "-74"), (None, 0), (True, 0)],
    )
    def test_invalid_coordinates(self, fake_overpass, latitude, longitude):
        calls = fake_overpass(three_shops())
        with pytest.raises(StoreLookupError):
            store_finder.find_nearby_stores(latitude, longitude, now=0)
        assert calls == []  # Never searched.

    def test_lookup_error_passes_through(self, fake_overpass):
        fake_overpass(StoreLookupError("down"))
        with pytest.raises(StoreLookupError):
            store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0)

    def test_second_search_nearby_uses_cache(self, fake_overpass):
        calls = fake_overpass(three_shops())
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000)
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000 + 60)
        assert len(calls) == 1

    def test_cache_still_valid_at_exactly_ten_minutes(self, fake_overpass):
        calls = fake_overpass(three_shops())
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000)
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000 + 600)
        assert len(calls) == 1

    def test_cache_expires_after_ten_minutes(self, fake_overpass):
        calls = fake_overpass(three_shops())
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000)
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000 + 601)
        assert len(calls) == 2

    def test_far_away_location_is_a_cache_miss(self, fake_overpass):
        calls = fake_overpass(three_shops())
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000)
        store_finder.find_nearby_stores(MY_LAT + 0.01, MY_LON, now=1001)  # ~1.1 km away
        assert len(calls) == 2

    def test_failed_search_is_not_cached(self, fake_overpass):
        calls = fake_overpass(StoreLookupError("down"))
        with pytest.raises(StoreLookupError):
            store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1000)
        fake_overpass(three_shops())
        assert len(store_finder.find_nearby_stores(MY_LAT, MY_LON, now=1001)) == 3
        assert len(calls) == 2  # searched again: the failure wasn't remembered

    def test_cache_hit_recomputes_distances_from_exact_position(self, fake_overpass):
        # Two positions ~40 m apart that round to the same cache key.
        start_lat, start_lon = 40.70010, -74.00010
        moved_lat = north_of(start_lat, 40)
        assert store_finder._cache_key(start_lat, start_lon) == store_finder._cache_key(moved_lat, start_lon)

        calls = fake_overpass([overpass_shop("node", 1, "Shop", north_of(start_lat, 100), start_lon)])
        first = store_finder.find_nearby_stores(start_lat, start_lon, now=0)
        second = store_finder.find_nearby_stores(moved_lat, start_lon, now=5)
        assert len(calls) == 1
        assert first[0]["distance_meters"] == pytest.approx(100, abs=0.5)
        assert second[0]["distance_meters"] == pytest.approx(60, abs=0.5)

    def test_cache_hit_resorts_for_new_position(self, fake_overpass):
        # A at +30 m, B at -30 m (south). From the start A is nearer by a hair;
        # after moving 40 m south (same cache key), B is nearer.
        start_lat, start_lon = 40.70040, -74.00010
        shops = [
            overpass_shop("node", 1, "Alpha", north_of(start_lat, 30), start_lon),
            overpass_shop("node", 2, "Beta", north_of(start_lat, -31), start_lon),
        ]
        fake_overpass(shops)
        moved_lat = north_of(start_lat, -40)
        assert store_finder._cache_key(start_lat, start_lon) == store_finder._cache_key(moved_lat, start_lon)
        assert store_finder.find_nearby_stores(start_lat, start_lon, now=0)[0]["name"] == "Alpha"
        assert store_finder.find_nearby_stores(moved_lat, start_lon, now=1)[0]["name"] == "Beta"

    def test_cache_never_holds_my_exact_coordinates(self, fake_overpass):
        # Shops deliberately NOT on my exact latitude or longitude.
        fake_overpass([
            overpass_shop("node", 1, "East Mart", MY_LAT + 0.002, MY_LON + 0.003),
            overpass_shop("node", 2, "West Mart", MY_LAT - 0.004, MY_LON - 0.005),
        ])
        store_finder.find_nearby_stores(MY_LAT, MY_LON, now=0)
        assert list(store_finder._cache.keys()) == [(40.712, -74.007)]
        cached_text = repr(store_finder._cache)
        assert "40.712345" not in cached_text
        assert "74.006789" not in cached_text
        # Cached stores hold only the store's own data, not my distance.
        for _, stores in store_finder._cache.values():
            for store in stores:
                assert "distance_meters" not in store

    def test_cache_does_not_grow_without_limit(self, fake_overpass):
        fake_overpass([])
        for step in range(store_finder.CACHE_MAX_ENTRIES + 10):
            store_finder.find_nearby_stores(step * 0.01, 0, now=step)
        assert len(store_finder._cache) <= store_finder.CACHE_MAX_ENTRIES


# ---------------------------------------------------------------------------
# choose_store_automatically
# ---------------------------------------------------------------------------


class TestChooseStoreAutomatically:
    def test_empty_list(self):
        assert store_finder.choose_store_automatically([], 10) is None

    def test_single_close_store_with_good_accuracy(self):
        only = nearby_result("node/1", "A", 50)
        assert store_finder.choose_store_automatically([only], 20) is only

    def test_clear_winner(self):
        stores = [nearby_result("node/1", "A", 30), nearby_result("node/2", "B", 500)]
        assert store_finder.choose_store_automatically(stores, 20) is stores[0]

    @pytest.mark.parametrize("accuracy, expected_pick", [(None, False), (100, True), (100.5, False), (101, False)])
    def test_accuracy_limit(self, accuracy, expected_pick):
        stores = [nearby_result("node/1", "A", 30), nearby_result("node/2", "B", 1000)]
        picked = store_finder.choose_store_automatically(stores, accuracy)
        assert (picked is not None) == expected_pick

    def test_nan_accuracy_never_auto_picks(self):
        # STAGE3: "Automatic selection only when it's clear: location
        # accuracy <= 100 m". An accuracy of NaN is not <= 100 m.
        stores = [nearby_result("node/1", "A", 30), nearby_result("node/2", "B", 1000)]
        assert store_finder.choose_store_automatically(stores, float("nan")) is None

    def test_infinite_accuracy_never_auto_picks(self):
        stores = [nearby_result("node/1", "A", 30)]
        assert store_finder.choose_store_automatically(stores, float("inf")) is None

    @pytest.mark.parametrize("distance, expected_pick", [(0, True), (200, True), (200.01, False), (201, False)])
    def test_distance_limit(self, distance, expected_pick):
        stores = [nearby_result("node/1", "A", distance), nearby_result("node/2", "B", 5000)]
        picked = store_finder.choose_store_automatically(stores, 10)
        assert (picked is not None) == expected_pick

    def test_distance_limit_single_store(self):
        assert store_finder.choose_store_automatically([nearby_result("node/1", "A", 201)], 10) is None

    @pytest.mark.parametrize(
        "accuracy, gap, expected_pick",
        [
            (10, 100, True),     # gap must be >= 100 (the minimum)
            (10, 99.9, False),
            (50, 100, True),
            (80, 99, False),
            (100, 100, True),    # max(100, 100) = 100
            (100, 99.99, False),
        ],
    )
    def test_gap_to_second_store(self, accuracy, gap, expected_pick):
        stores = [nearby_result("node/1", "A", 50), nearby_result("node/2", "B", 50 + gap)]
        picked = store_finder.choose_store_automatically(stores, accuracy)
        assert (picked is not None) == expected_pick

    def test_gap_uses_accuracy_when_bigger_than_100(self):
        # Accuracy can't be above 100 and still auto-pick, so the max(...)
        # only matters at exactly 100; checked above. Here: accuracy 0.
        stores = [nearby_result("node/1", "A", 0), nearby_result("node/2", "B", 100)]
        assert store_finder.choose_store_automatically(stores, 0) is stores[0]

    def test_two_stores_at_same_distance(self):
        stores = [nearby_result("node/1", "A", 50), nearby_result("node/2", "B", 50)]
        assert store_finder.choose_store_automatically(stores, 5) is None


# ===========================================================================
# 2. services.py
# ===========================================================================


class TestNormalizeChainName:
    @pytest.mark.parametrize("raw", ["ShopRite", "Shoprite", "Shop-Rite", "  SHOPRITE  ", "shop‑rite".replace("‑", "-")])
    def test_shoprite_variants(self, raw):
        assert services.normalize_chain_name(raw) == "shoprite"

    @pytest.mark.parametrize("raw", ["Trader Joe's", "Trader Joes", "trader  joe’s", "TRADER JOE`S"])
    def test_apostrophes(self, raw):
        assert services.normalize_chain_name(raw) == "trader joes"

    @pytest.mark.parametrize("raw", [None, "", "   ", "!!!", "​"])
    def test_nothing_usable_means_no_chain(self, raw):
        assert services.normalize_chain_name(raw) is None

    def test_other_punctuation_becomes_space(self):
        assert services.normalize_chain_name("Stop&Shop") == "stop shop"

    def test_unicode_kept(self):
        assert services.normalize_chain_name("Café Épicerie") == "café épicerie"


class TestAddManualStore:
    def test_name_only(self, app):
        store = services.add_manual_store("Corner Grocer")
        fresh()
        saved = db.session.get(Store, store.id)
        assert saved.name == "Corner Grocer"
        assert saved.chain_name is None and saved.chain_key is None
        assert saved.address is None and saved.osm_id is None
        assert saved.latitude is None and saved.longitude is None

    def test_all_fields_and_chain_key(self, app):
        store = services.add_manual_store("  ShopRite  of  Town ", "Shop-Rite", " 1  Main St ")
        assert store.name == "ShopRite of Town"
        assert store.chain_name == "Shop-Rite"
        assert store.chain_key == "shoprite"
        assert store.address == "1 Main St"

    @pytest.mark.parametrize("name", [None, "", "    ", "​"])
    def test_name_required(self, app, name):
        with pytest.raises(services.GroceryError):
            services.add_manual_store(name, "Chain", "Address")
        assert store_count() == 0

    def test_length_limits(self, app):
        services.add_manual_store("N" * 120, "C" * 120, "A" * 255)
        with pytest.raises(services.GroceryError, match="name"):
            services.add_manual_store("N" * 121)
        with pytest.raises(services.GroceryError, match="chain"):
            services.add_manual_store("Name", "C" * 121)
        with pytest.raises(services.GroceryError, match="address"):
            services.add_manual_store("Name", None, "A" * 256)
        assert store_count() == 1

    def test_same_name_and_address_reuses_store(self, app):
        first = services.add_manual_store("Corner Grocer", None, "7 Elm St")
        again = services.add_manual_store("  corner   GROCER ", "Some Chain", " 7  ELM st ")
        assert again.id == first.id
        assert store_count() == 1

    def test_same_name_no_address_reuses_store(self, app):
        first = services.add_manual_store("Corner Grocer")
        assert services.add_manual_store("corner grocer", None, "  ").id == first.id
        assert store_count() == 1

    def test_same_name_different_address_is_new_store(self, app):
        services.add_manual_store("FreshWay", None, "1 Main St")
        services.add_manual_store("FreshWay", None, "2 Main St")
        services.add_manual_store("FreshWay")
        assert store_count() == 3


class TestSaveNearbyStore:
    @pytest.mark.parametrize(
        "osm_id",
        [None, "", "node", "node/", "node/abc", "foo/1", "Node/1", "node/1 ", " node/1",
         "node/1/2", "node/-1", "node/1;DROP TABLE store", "node/" + "9" * 20, 123],
    )
    def test_bad_osm_id(self, app, osm_id):
        with pytest.raises(services.GroceryError):
            services.save_nearby_store(osm_id, "Shop", None, None, 40, -74)
        assert store_count() == 0

    def test_creates_store(self, app):
        store = services.save_nearby_store("way/42", "  Big  Mart ", "Big Mart", "1 Road", "40.5", "-74.25")
        fresh()
        saved = db.session.get(Store, store.id)
        assert saved.osm_id == "way/42"
        assert saved.name == "Big Mart"
        assert saved.chain_key == "big mart"
        assert (saved.latitude, saved.longitude) == (40.5, -74.25)

    def test_second_save_reuses_and_updates(self, app):
        first = services.save_nearby_store("node/7", "Old Name", "OldChain", "Old St", 40, -74)
        second = services.save_nearby_store("node/7", "New Name", None, None, 41, -75)
        assert second.id == first.id
        assert store_count() == 1
        fresh()
        saved = db.session.get(Store, first.id)
        assert saved.name == "New Name"
        assert saved.chain_name is None and saved.chain_key is None
        assert saved.address is None
        assert (saved.latitude, saved.longitude) == (41, -75)

    def test_keeps_favorite_and_visits_when_updated(self, app):
        store = services.save_nearby_store("node/7", "Shop", None, None, 40, -74)
        services.toggle_favorite(store.id)
        services.choose_store_for_trip(store.id, now=datetime(2026, 1, 1))
        services.save_nearby_store("node/7", "Shop", None, None, 40, -74)
        fresh()
        saved = db.session.get(Store, store.id)
        assert saved.is_favorite is True
        assert saved.last_visited_at == datetime(2026, 1, 1)

    @pytest.mark.parametrize(
        "latitude, longitude",
        [("abc", "-74"), (None, -74), ("nan", "0"), ("inf", "0"), ("91", "0"), ("0", "-180.1"), ("", "")],
    )
    def test_bad_coordinates_saved_as_none(self, app, latitude, longitude):
        store = services.save_nearby_store("node/1", "Shop", None, None, latitude, longitude)
        fresh()
        saved = db.session.get(Store, store.id)
        assert saved.latitude is None and saved.longitude is None

    def test_name_required_and_limited(self, app):
        with pytest.raises(services.GroceryError):
            services.save_nearby_store("node/1", "   ", None, None, 40, -74)
        with pytest.raises(services.GroceryError):
            services.save_nearby_store("node/1", "x" * 121, None, None, 40, -74)
        assert store_count() == 0

    def test_database_refuses_duplicate_osm_id(self, app):
        db.session.add(Store(name="A", osm_id="node/5"))
        db.session.commit()
        db.session.add(Store(name="B", osm_id="node/5"))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_two_branches_of_a_chain_are_two_rows(self, app):
        a = services.save_nearby_store("node/1", "ShopRite", "ShopRite", "1 A St", 40, -74)
        b = services.save_nearby_store("node/2", "ShopRite", "Shoprite", "9 B St", 40.1, -74)
        assert a.id != b.id
        assert a.chain_key == b.chain_key == "shoprite"


def add_to_trip(name):
    """Put a one-off item on the active trip; returns its TripItem."""
    item, _ = services.add_item(name, as_staple=False, add_to_trip=True)
    trip = services.get_active_trip()
    return services.find_trip_item(trip, item)


class TestChooseStoreForTrip:
    def test_creates_trip_if_needed(self, app):
        store = services.add_manual_store("Shop")
        assert Trip.query.count() == 0
        services.choose_store_for_trip(store.id, now=datetime(2026, 3, 4, 5, 6))
        fresh()
        trips = Trip.query.all()
        assert len(trips) == 1
        assert trips[0].status == TRIP_ACTIVE
        assert trips[0].store_id == store.id
        assert db.session.get(Store, store.id).last_visited_at == datetime(2026, 3, 4, 5, 6)

    def test_uses_existing_trip(self, app):
        add_to_trip("Milk")
        store = services.add_manual_store("Shop")
        services.choose_store_for_trip(store.id)
        fresh()
        assert Trip.query.count() == 1
        assert services.get_active_trip().store_id == store.id

    def test_choosing_again_updates_last_visit(self, app):
        store = services.add_manual_store("Shop")
        services.choose_store_for_trip(store.id, now=datetime(2026, 1, 1))
        services.choose_store_for_trip(store.id, now=datetime(2026, 2, 1))
        fresh()
        assert db.session.get(Store, store.id).last_visited_at == datetime(2026, 2, 1)

    def test_switching_mid_trip_keeps_items_and_purchase_stores(self, app):
        first_store = services.add_manual_store("First")
        second_store = services.add_manual_store("Second")
        milk = add_to_trip("Milk")
        eggs = add_to_trip("Eggs")
        bread = add_to_trip("Bread")
        services.choose_store_for_trip(first_store.id)
        services.check_off(milk.id)

        services.choose_store_for_trip(second_store.id)
        services.check_off(eggs.id)

        fresh()
        trip = services.get_active_trip()
        assert trip.store_id == second_store.id
        assert sorted(ti.item.display_name for ti in trip.trip_items) == ["Bread", "Eggs", "Milk"]
        purchases = {p.item.display_name: p.store_id for p in PurchaseHistory.query.all()}
        assert purchases == {"Milk": first_store.id, "Eggs": second_store.id}
        assert db.session.get(TripItem, bread.id).is_checked is False

    @pytest.mark.parametrize("store_id", [0, -1, 999, 2**63, 10**30, None])
    def test_unknown_store(self, app, store_id):
        with pytest.raises(services.GroceryError):
            services.choose_store_for_trip(store_id)
        assert Trip.query.count() == 0


class TestFavoritesAndCurrentStore:
    def test_toggle_favorite(self, app):
        store = services.add_manual_store("Shop")
        assert services.toggle_favorite(store.id).is_favorite is True
        assert services.toggle_favorite(store.id).is_favorite is False
        fresh()
        assert db.session.get(Store, store.id).is_favorite is False

    def test_toggle_unknown_store(self, app):
        with pytest.raises(services.GroceryError):
            services.toggle_favorite(12345)

    def test_current_store_none_without_trip(self, app):
        assert services.get_current_store() is None

    def test_current_store_none_when_trip_has_no_store(self, app):
        add_to_trip("Milk")
        assert services.get_current_store() is None

    def test_current_store(self, app):
        store = services.add_manual_store("Shop")
        services.choose_store_for_trip(store.id)
        assert services.get_current_store().id == store.id

    def test_finished_trip_has_no_current_store(self, app):
        store = services.add_manual_store("Shop")
        services.choose_store_for_trip(store.id)
        services.finish_trip(services.get_active_trip().id, carry_over_unchecked=False)
        assert services.get_current_store() is None


class TestStorePickerLists:
    def visit(self, name, when, osm_id=None):
        if osm_id:
            store = services.save_nearby_store(osm_id, name, None, None, 40, -74)
        else:
            store = services.add_manual_store(name)
        services.choose_store_for_trip(store.id, now=when)
        return store

    def test_empty(self, app):
        assert services.get_store_picker_lists() == {"favorites": [], "recent": [], "nearby": []}

    def test_favorites_sorted_by_name(self, app):
        for name in ["Zed Mart", "Alpha Foods", "Mid Market"]:
            services.toggle_favorite(services.add_manual_store(name).id)
        lists = services.get_store_picker_lists()
        assert [s.name for s in lists["favorites"]] == ["Alpha Foods", "Mid Market", "Zed Mart"]

    def test_recent_is_last_five_newest_first_without_favorites(self, app):
        start = datetime(2026, 1, 1)
        stores = [self.visit(f"Store {n}", start + timedelta(days=n)) for n in range(7)]
        services.toggle_favorite(stores[6].id)  # newest visit, but a favorite
        services.add_manual_store("Never visited")
        lists = services.get_store_picker_lists()
        assert [s.name for s in lists["favorites"]] == ["Store 6"]
        assert [s.name for s in lists["recent"]] == ["Store 5", "Store 4", "Store 3", "Store 2", "Store 1"]

    def test_nearby_skips_stores_already_listed(self, app):
        start = datetime(2026, 1, 1)
        favorite = services.save_nearby_store("node/1", "Fav Shop", None, None, 40, -74)
        services.toggle_favorite(favorite.id)
        self.visit("Recent Shop", start, osm_id="node/2")
        results = [
            nearby_result("node/1", "Fav Shop", 10),
            nearby_result("node/2", "Recent Shop", 20),
            nearby_result("node/3", "New Shop", 30),
        ]
        nearby = services.get_store_picker_lists(results)["nearby"]
        assert [r["osm_id"] for r in nearby] == ["node/3"]
        assert nearby[0]["saved_store"] is None
        assert nearby[0]["distance_meters"] == 30

    def test_nearby_saved_store_attached_when_not_listed_above(self, app):
        start = datetime(2026, 1, 1)
        old = self.visit("Old Visit", start, osm_id="node/1")
        for n in range(5):  # pushes "Old Visit" out of the 5 recent stores
            self.visit(f"Store {n}", start + timedelta(days=n + 1))
        nearby = services.get_store_picker_lists([nearby_result("node/1", "Old Visit", 10)])["nearby"]
        assert len(nearby) == 1
        assert nearby[0]["saved_store"].id == old.id

    def test_nearby_order_kept(self, app):
        results = [nearby_result(f"node/{n}", f"S{n}", n * 100) for n in range(1, 5)]
        nearby = services.get_store_picker_lists(results)["nearby"]
        assert [r["name"] for r in nearby] == ["S1", "S2", "S3", "S4"]


class TestLocateStore:
    def test_auto_select_creates_exactly_one_store(self, app, fake_overpass):
        fake_overpass([
            overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 30), MY_LON, brand="FreshWay"),
            overpass_shop("node", 2, "Far Away", north_of(MY_LAT, 900), MY_LON),
        ])
        store, nearby = services.locate_store(str(MY_LAT), str(MY_LON), "15")
        assert store.name == "Right Here"
        assert nearby == []
        assert store_count() == 1
        saved = Store.query.one()
        assert saved.osm_id == "node/1"
        assert saved.chain_key == "freshway"
        # The STORE's coordinates are saved, not mine.
        assert saved.latitude == pytest.approx(north_of(MY_LAT, 30))
        assert saved.latitude != MY_LAT
        assert services.get_current_store().id == saved.id

    def test_auto_select_twice_still_one_store(self, app, fake_overpass):
        fake_overpass([overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 30), MY_LON)])
        services.locate_store(MY_LAT, MY_LON, 15)
        services.locate_store(MY_LAT, MY_LON, 15)
        assert store_count() == 1
        assert Trip.query.count() == 1

    def test_ask_when_not_clear(self, app, fake_overpass):
        fake_overpass([
            overpass_shop("node", 1, "Shop A", north_of(MY_LAT, 30), MY_LON),
            overpass_shop("node", 2, "Shop B", north_of(MY_LAT, 60), MY_LON),
        ])
        store, nearby = services.locate_store(MY_LAT, MY_LON, 15)
        assert store is None
        assert [r["name"] for r in nearby] == ["Shop A", "Shop B"]
        assert all(r["saved_store"] is None for r in nearby)
        assert store_count() == 0
        assert Trip.query.count() == 0

    @pytest.mark.parametrize("accuracy", [None, "", "abc", "150"])
    def test_unknown_or_poor_accuracy_asks(self, app, fake_overpass, accuracy):
        fake_overpass([overpass_shop("node", 1, "Only Shop", north_of(MY_LAT, 30), MY_LON)])
        store, nearby = services.locate_store(MY_LAT, MY_LON, accuracy)
        assert store is None
        assert len(nearby) == 1
        assert store_count() == 0

    def test_nan_accuracy_asks(self, app, fake_overpass):
        # STAGE3: auto-pick only when accuracy <= 100 m. "nan" is not a
        # usable accuracy, so the app must ask instead of picking.
        fake_overpass([overpass_shop("node", 1, "Only Shop", north_of(MY_LAT, 30), MY_LON)])
        store, _ = services.locate_store(MY_LAT, MY_LON, "nan")
        assert store is None
        assert store_count() == 0

    @pytest.mark.parametrize(
        "latitude, longitude",
        [("abc", "1"), (None, None), ("", ""), ("91", "0"), ("nan", "0"), ("0", "inf")],
    )
    def test_bad_location(self, app, fake_overpass, latitude, longitude):
        calls = fake_overpass([])
        with pytest.raises(StoreLookupError):
            services.locate_store(latitude, longitude, "10")
        assert calls == []

    def test_lookup_failure_propagates_and_saves_nothing(self, app, fake_overpass):
        fake_overpass(StoreLookupError("down"))
        with pytest.raises(StoreLookupError):
            services.locate_store(MY_LAT, MY_LON, 10)
        assert store_count() == 0
        assert Trip.query.count() == 0


# ===========================================================================
# 3. Routes
# ===========================================================================


def post_location(client, headers=None, latitude=MY_LAT, longitude=MY_LON, accuracy=15):
    return client.post(
        "/stores/nearby",
        data={"latitude": str(latitude), "longitude": str(longitude), "accuracy": str(accuracy)},
        headers=headers or {},
    )


def assert_no_crash(response):
    body = response.get_data(as_text=True)
    assert response.status_code < 500
    assert "Traceback" not in body
    assert "StoreLookupError" not in body and "GroceryError" not in body


class TestStoresPage:
    def test_empty_picker(self, client):
        response = client.get("/stores")
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Choose a store" in body
        assert "Near you" in body and "Add a store" in body
        assert "Favorites" not in body and "Recent" not in body
        assert 'data-auto-locate="0"' in body
        assert "js/location.js" in body
        assert 'id="add-form"' not in body  # no grocery add bar on this page

    def test_locate_flag(self, client):
        assert 'data-auto-locate="1"' in client.get("/stores?locate=1").get_data(as_text=True)
        assert 'data-auto-locate="0"' in client.get("/stores?locate=yes").get_data(as_text=True)

    def test_section_order(self, app, client):
        services.toggle_favorite(services.add_manual_store("Fav Shop").id)
        recent = services.add_manual_store("Recent Shop")
        services.choose_store_for_trip(recent.id)
        body = client.get("/stores").get_data(as_text=True)
        positions = [body.index(word) for word in ["Favorites", "Fav Shop", "Recent", "Recent Shop", "Near you", "Add a store"]]
        assert positions == sorted(positions)
        assert "✓ Current" in body

    def test_store_names_are_escaped(self, app, client):
        services.toggle_favorite(services.add_manual_store("<script>alert(1)</script>").id)
        body = client.get("/stores").get_data(as_text=True)
        assert "<script>alert(1)</script>" not in body
        assert "&lt;script&gt;" in body


class TestNearbyRoute:
    @pytest.mark.parametrize(
        "problem, words",
        [
            ("denied", "Location is turned off"),
            ("insecure", "secure (https)"),
            ("timeout", "took too long"),
            ("unsupported", "can't share your location"),
            ("unavailable", "isn't available right now"),
            ("something-odd", "isn't available right now"),
            ("<b>x</b>", "isn't available right now"),
        ],
    )
    def test_location_problems(self, client, fake_overpass, htmx_headers, problem, words):
        calls = fake_overpass([])
        response = client.post("/stores/nearby", data={"problem": problem}, headers=htmx_headers)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert words in body
        assert "Pick a store above, or add one below." in body
        assert "<b>x</b>" not in body
        assert calls == []  # no search was made

    def test_retry_button_only_when_it_could_help(self, client, htmx_headers):
        denied = client.post("/stores/nearby", data={"problem": "denied"}, headers=htmx_headers)
        insecure = client.post("/stores/nearby", data={"problem": "insecure"}, headers=htmx_headers)
        assert "Try again" in denied.get_data(as_text=True)
        assert "Try again" not in insecure.get_data(as_text=True)

    def test_lookup_failure_message(self, client, fake_overpass, htmx_headers):
        fake_overpass(StoreLookupError("The store search took too long."))
        response = post_location(client, htmx_headers)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "The store search took too long." in body
        assert "Try again" in body
        assert_no_crash(response)

    @pytest.mark.parametrize(
        "failure",
        [requests.Timeout("x"), requests.ConnectionError("x"), make_response(500), make_response(body=b"<html>"),
         make_response(body=b'{"elements": 5}')],
    )
    def test_overpass_failures_through_real_fetch(self, client, monkeypatch, htmx_headers, failure):
        def post(url, **kwargs):
            if isinstance(failure, BaseException):
                raise failure
            return failure

        monkeypatch.setattr(store_finder.http_session, "post", post)
        response = post_location(client, htmx_headers)
        assert response.status_code == 200
        assert "Pick a store above, or add one below." in response.get_data(as_text=True)
        assert_no_crash(response)

    def test_malformed_elements_do_not_crash(self, client, fake_overpass, htmx_headers):
        fake_overpass([None, 5, "x", {"type": "node", "id": "1", "tags": {"name": "Bad"}},
                       overpass_shop("node", 1, "Good Shop", north_of(MY_LAT, 500), MY_LON)])
        response = post_location(client, htmx_headers, accuracy=500)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Good Shop" in body and "Bad" not in body
        assert_no_crash(response)

    @pytest.mark.parametrize(
        "data",
        [{}, {"latitude": "abc", "longitude": "1"}, {"latitude": "999", "longitude": "0"},
         {"latitude": "nan", "longitude": "nan"}, {"latitude": "1e999", "longitude": "0"}],
    )
    def test_bad_location_values(self, client, fake_overpass, htmx_headers, data):
        calls = fake_overpass([])
        response = client.post("/stores/nearby", data=data, headers=htmx_headers)
        assert response.status_code == 200
        assert "That location doesn&#39;t look right." in response.get_data(as_text=True)
        assert calls == []

    def test_no_stores_found(self, client, fake_overpass, htmx_headers):
        fake_overpass([])
        response = post_location(client, htmx_headers)
        assert "No grocery stores found within 2 km" in response.get_data(as_text=True)

    def test_list_of_stores(self, app, client, fake_overpass, htmx_headers):
        fake_overpass(three_shops())
        response = post_location(client, htmx_headers, accuracy=300)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert body.index("Near Mart") < body.index("Middle Mart") < body.index("Far Mart")
        assert "100 m" in body and "700 m" in body and "1.5 km" in body
        assert "OpenStreetMap" in body
        assert 'name="osm_id" value="node/1"' in body
        assert store_count() == 0  # showing a list saves nothing

    def test_list_uses_saved_store_id_when_known(self, app, client, fake_overpass, htmx_headers):
        saved = services.save_nearby_store("node/1", "Near Mart", None, None, north_of(MY_LAT, 100), MY_LON)
        fake_overpass(three_shops())
        body = post_location(client, htmx_headers, accuracy=300).get_data(as_text=True)
        assert f"/stores/{saved.id}/choose" in body
        assert 'value="node/1"' not in body

    def test_shop_names_from_map_are_escaped(self, client, fake_overpass, htmx_headers):
        fake_overpass([overpass_shop("node", 1, '<img src=x onerror=alert(1)>', north_of(MY_LAT, 900), MY_LON)])
        body = post_location(client, htmx_headers, accuracy=300).get_data(as_text=True)
        assert "<img src=x" not in body

    def test_auto_select_redirects_to_trip(self, app, client, fake_overpass, htmx_headers):
        fake_overpass([overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 20), MY_LON)])
        response = post_location(client, htmx_headers, accuracy=10)
        assert response.status_code == 200
        assert response.headers["HX-Redirect"] == "/trip"
        trip_page = client.get("/trip").get_data(as_text=True)
        assert "You&#39;re at Right Here" in trip_page or "You're at Right Here" in trip_page
        assert "Shopping at" in trip_page and "Change" in trip_page
        assert store_count() == 1

    def test_auto_select_without_htmx_redirects(self, client, fake_overpass):
        fake_overpass([overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 20), MY_LON)])
        response = post_location(client, accuracy=10)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/trip")

    def test_nan_accuracy_does_not_auto_select(self, app, client, fake_overpass, htmx_headers):
        # STAGE3: auto-pick only when accuracy <= 100 m.
        fake_overpass([overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 20), MY_LON)])
        response = post_location(client, htmx_headers, accuracy="NaN")
        assert "HX-Redirect" not in response.headers
        assert store_count() == 0

    def test_my_coordinates_never_stored_or_logged(self, app, client, fake_overpass, htmx_headers, caplog):
        caplog.set_level(logging.DEBUG)
        fake_overpass([
            overpass_shop("node", 1, "Right Here", north_of(MY_LAT, 20), MY_LON),
            overpass_shop("node", 2, "Elsewhere", north_of(MY_LAT, 1200), MY_LON),
        ])
        post_location(client, htmx_headers, accuracy=300)  # list path
        post_location(client, htmx_headers, accuracy=10)    # auto-select path
        fresh()
        for store in Store.query.all():
            assert store.latitude != pytest.approx(MY_LAT, abs=1e-7)
            assert not (store.latitude == MY_LAT and store.longitude == MY_LON)
        for trip in Trip.query.all():
            assert "40.712345" not in repr(trip.__dict__)
        assert "40.712345" not in caplog.text
        assert "74.006789" not in caplog.text

    def test_location_get_not_allowed(self, client):
        # The location must be sent in a POST body, never in a URL.
        response = client.get(f"/stores/nearby?latitude={MY_LAT}&longitude={MY_LON}")
        assert response.status_code == 405


class TestChooseRoutes:
    def test_choose_saved_store(self, app, client, htmx_headers):
        store = services.add_manual_store("Corner Grocer")
        response = client.post(f"/stores/{store.id}/choose", headers=htmx_headers)
        assert response.headers["HX-Redirect"] == "/trip"
        assert services.get_current_store().id == store.id
        assert "Shopping at Corner Grocer." in client.get("/trip").get_data(as_text=True)

    def test_choose_without_htmx_redirects(self, app, client):
        store = services.add_manual_store("Corner Grocer")
        response = client.post(f"/stores/{store.id}/choose")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/trip")

    @pytest.mark.parametrize("store_id", ["999", "0", "99999999999999999999999"])
    def test_choose_unknown_store(self, client, htmx_headers, store_id):
        response = client.post(f"/stores/{store_id}/choose", headers=htmx_headers)
        body = response.get_data(as_text=True)
        assert response.status_code in (200, 404)
        assert_no_crash(response)
        if response.status_code == 200:
            assert "That store no longer exists." in body
        assert Trip.query.count() == 0

    def test_choose_negative_id_is_404(self, client):
        assert client.post("/stores/-1/choose").status_code == 404

    def test_choose_nearby_saves_and_chooses(self, app, client, htmx_headers):
        response = client.post("/stores/choose-nearby", headers=htmx_headers, data={
            "osm_id": "way/77", "name": "Big Mart", "chain_name": "Big-Mart",
            "address": "1 Road", "latitude": "40.5", "longitude": "-74.25",
        })
        assert response.headers["HX-Redirect"] == "/trip"
        store = Store.query.one()
        assert (store.osm_id, store.name, store.chain_key) == ("way/77", "Big Mart", "bigmart")
        assert services.get_current_store().id == store.id

    def test_choose_nearby_twice_reuses_row(self, app, client, htmx_headers):
        data = {"osm_id": "node/5", "name": "Shop", "latitude": "40", "longitude": "-74"}
        client.post("/stores/choose-nearby", headers=htmx_headers, data=data)
        client.post("/stores/choose-nearby", headers=htmx_headers, data=data)
        assert store_count() == 1

    @pytest.mark.parametrize(
        "data",
        [
            {},
            {"osm_id": "evil", "name": "Shop"},
            {"osm_id": "node/1 OR 1=1", "name": "Shop"},
            {"osm_id": "node/1"},
            {"osm_id": "node/1", "name": "   "},
            {"osm_id": "node/1", "name": "x" * 121},
            {"osm_id": "node/1", "name": "Shop", "address": "a" * 256},
        ],
    )
    def test_choose_nearby_tampered(self, client, htmx_headers, data):
        response = client.post("/stores/choose-nearby", headers=htmx_headers, data=data)
        assert response.status_code == 200
        assert "HX-Redirect" not in response.headers
        assert 'role="alert"' in response.get_data(as_text=True)
        assert_no_crash(response)
        assert store_count() == 0
        assert Trip.query.count() == 0

    def test_choose_nearby_bad_coordinates_still_chooses(self, app, client, htmx_headers):
        response = client.post("/stores/choose-nearby", headers=htmx_headers, data={
            "osm_id": "node/1", "name": "Shop", "latitude": "north", "longitude": "1e999",
        })
        assert response.headers["HX-Redirect"] == "/trip"
        store = Store.query.one()
        assert store.latitude is None and store.longitude is None


class TestManualRoute:
    def test_add_and_choose(self, app, client, htmx_headers):
        response = client.post("/stores/manual", headers=htmx_headers,
                               data={"name": "Corner Grocer", "chain_name": "", "address": "7 Elm St"})
        assert response.headers["HX-Redirect"] == "/trip"
        assert services.get_current_store().name == "Corner Grocer"
        assert "Added Corner Grocer. Shopping there now." in client.get("/trip").get_data(as_text=True)

    def test_same_again_reuses(self, app, client, htmx_headers):
        client.post("/stores/manual", headers=htmx_headers, data={"name": "Corner Grocer", "address": "7 Elm St"})
        client.post("/stores/manual", headers=htmx_headers, data={"name": "CORNER grocer ", "address": "7  elm st"})
        assert store_count() == 1

    def test_error_keeps_typed_values(self, client, htmx_headers):
        response = client.post("/stores/manual", headers=htmx_headers,
                               data={"name": "   ", "chain_name": "My Chain", "address": "12 Typed Rd"})
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert response.headers["HX-Retarget"] == "#page-content"
        assert "Please type the store&#39;s name." in body or "Please type the store's name." in body
        assert 'value="My Chain"' in body
        assert 'value="12 Typed Rd"' in body
        assert store_count() == 0

    def test_too_long_keeps_typed_name(self, client, htmx_headers):
        long_name = "N" * 121
        body = client.post("/stores/manual", headers=htmx_headers, data={"name": long_name}).get_data(as_text=True)
        assert "too long" in body
        assert f'value="{long_name}"' in body

    def test_typed_values_are_escaped(self, client, htmx_headers):
        body = client.post("/stores/manual", headers=htmx_headers,
                           data={"name": "", "address": '"><script>x</script>'}).get_data(as_text=True)
        assert "<script>x</script>" not in body

    def test_error_without_htmx_redirects_with_message(self, client):
        response = client.post("/stores/manual", data={"name": ""})
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/stores")
        assert "Please type the store" in client.get("/stores").get_data(as_text=True)


class TestFavoriteRoute:
    def test_htmx_refreshes_only_saved_stores(self, app, client, htmx_headers):
        store = services.add_manual_store("Corner Grocer")
        response = client.post(f"/stores/{store.id}/favorite", headers=htmx_headers)
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        assert response.headers["HX-Retarget"] == "#saved-stores"
        assert response.headers["HX-Reswap"] == "outerHTML"
        assert 'id="saved-stores"' in body
        assert "Added to favorites: Corner Grocer." in body
        assert "Near you" not in body  # the nearby list is left alone
        assert 'aria-pressed="true"' in body
        fresh()
        assert db.session.get(Store, store.id).is_favorite is True

    def test_toggle_back(self, app, client, htmx_headers):
        store = services.add_manual_store("Corner Grocer")
        client.post(f"/stores/{store.id}/favorite", headers=htmx_headers)
        body = client.post(f"/stores/{store.id}/favorite", headers=htmx_headers).get_data(as_text=True)
        assert "Removed from favorites: Corner Grocer." in body
        fresh()
        assert db.session.get(Store, store.id).is_favorite is False

    def test_without_htmx_redirects(self, app, client):
        store = services.add_manual_store("Corner Grocer")
        response = client.post(f"/stores/{store.id}/favorite")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/stores")

    @pytest.mark.parametrize("store_id", ["424242", "99999999999999999999999"])
    def test_unknown_store(self, client, htmx_headers, store_id):
        response = client.post(f"/stores/{store_id}/favorite", headers=htmx_headers)
        assert_no_crash(response)
        if response.status_code == 200:
            assert "That store no longer exists." in response.get_data(as_text=True)


class TestTripHeader:
    def test_no_store_shows_start_trip(self, client):
        body = client.get("/trip").get_data(as_text=True)
        assert "Start trip" in body
        assert 'action="/stores"' in body
        assert 'name="locate" value="1"' in body
        assert "Shopping at" not in body

    def test_store_shown_with_change_link(self, app, client):
        store = services.add_manual_store("Corner Grocer", None, "7 Elm St")
        services.choose_store_for_trip(store.id)
        body = client.get("/trip").get_data(as_text=True)
        assert "Shopping at" in body
        assert "Corner Grocer" in body and "7 Elm St" in body
        assert "Change" in body
        assert 'href="/stores"' in body
        assert "Start trip" not in body

    def test_trip_partial_after_action_keeps_store(self, app, client, htmx_headers):
        trip_item = add_to_trip("Milk")
        store = services.add_manual_store("Corner Grocer")
        services.choose_store_for_trip(store.id)
        body = client.post(f"/trip-items/{trip_item.id}/check", headers=htmx_headers).get_data(as_text=True)
        assert "Corner Grocer" in body
        purchase = PurchaseHistory.query.one()
        assert purchase.store_id == store.id


class TestCsrf:
    @pytest.mark.parametrize(
        "path, data",
        [
            ("/stores/nearby", {"latitude": "40", "longitude": "-74", "accuracy": "10"}),
            ("/stores/nearby", {"problem": "denied"}),
            ("/stores/1/choose", {}),
            ("/stores/choose-nearby", {"osm_id": "node/1", "name": "Shop"}),
            ("/stores/manual", {"name": "Shop"}),
            ("/stores/1/favorite", {}),
        ],
    )
    def test_post_without_token_is_refused(self, csrf_app, fake_overpass, path, data):
        fake_overpass([overpass_shop("node", 1, "Shop", 40.0001, -74)])
        db.session.add(Store(name="Existing"))
        db.session.commit()
        client = csrf_app.test_client()
        response = client.post(path, data=data)
        assert response.status_code == 400
        assert "out of date" in response.get_data(as_text=True)
        fresh()
        assert Store.query.count() == 1
        assert Trip.query.count() == 0
        assert Store.query.one().is_favorite is False

    def test_post_with_token_works(self, csrf_app):
        client = csrf_app.test_client()
        page = client.get("/stores").get_data(as_text=True)
        token = page.split('name="csrf_token" value="')[1].split('"')[0]
        response = client.post("/stores/manual", data={"name": "Shop", "csrf_token": token},
                               headers={"HX-Request": "true"})
        assert response.headers["HX-Redirect"] == "/trip"
