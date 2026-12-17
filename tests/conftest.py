"""Shared test fixtures.

Every test gets its own temporary SQLite file, so tests never touch
instance/grocery.db and never affect each other.
"""

import os
import sys
import threading

import pytest
from werkzeug.serving import make_server

# Let tests import app.py, models.py, services.py from the project root.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

# A developer's .env (say, APP_ENV=production after following the deploy
# steps) must not change how the tests run. app.py loads .env when it's
# imported, but never overwrites a setting that already exists, so set
# these first. (Tests that need production mode set it themselves.)
for setting in ("APP_ENV", "APP_PASSWORD", "SECRET_KEY", "FLASK_DEBUG", "HOST", "DATABASE_URL"):
    os.environ[setting] = ""

import store_finder  # noqa: E402
from app import create_app  # noqa: E402
from models import db  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_store_search(monkeypatch):
    """Tests must never call the real OpenStreetMap service.

    Any test that reaches the network by accident fails loudly instead.
    Use the `fake_overpass` fixture to supply pretend search results.
    Also empties the search cache so tests can't affect each other.
    """
    def refuse(*args, **kwargs):
        raise AssertionError("A test tried to call the real Overpass API. Use fake_overpass.")

    monkeypatch.setattr(store_finder.http_session, "post", refuse)
    store_finder.clear_cache()
    yield
    store_finder.clear_cache()


@pytest.fixture
def fake_overpass(monkeypatch):
    """Replace the Overpass search with a fake.

    Usage:
        fake_overpass([overpass_shop("node", 1, "FreshWay", 40.0, -74.0)])
    Returns a list that records each (latitude, longitude) searched.
    Pass an Exception instance instead of a list to make the search fail.
    """
    calls = []

    def install(elements_or_error):
        def fake_fetch(latitude, longitude):
            calls.append((latitude, longitude))
            if isinstance(elements_or_error, Exception):
                raise elements_or_error
            return elements_or_error

        monkeypatch.setattr(store_finder, "fetch_overpass_elements", fake_fetch)
        return calls

    return install


def overpass_shop(element_type, element_id, name, latitude, longitude, **tags):
    """Build one fake Overpass result, shaped like the real API's JSON."""
    element = {"type": element_type, "id": element_id, "tags": {"shop": "supermarket", "name": name, **tags}}
    if element_type == "node":
        element.update({"lat": latitude, "lon": longitude})
    else:
        element["center"] = {"lat": latitude, "lon": longitude}
    return element


def _make_app(tmp_path, csrf_enabled):
    database_file = tmp_path / "test.db"
    return create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_file}",
            "WTF_CSRF_ENABLED": csrf_enabled,
        }
    )


@pytest.fixture
def app(tmp_path):
    """App with CSRF switched off, so route tests can post forms directly."""
    flask_app = _make_app(tmp_path, csrf_enabled=False)
    with flask_app.app_context():
        yield flask_app
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def csrf_app(tmp_path):
    """App with CSRF protection ON, for testing that protection."""
    flask_app = _make_app(tmp_path, csrf_enabled=True)
    with flask_app.app_context():
        yield flask_app
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def htmx_headers():
    """Headers HTMX sends, so routes return the partial instead of redirecting."""
    return {"HX-Request": "true"}


@pytest.fixture
def live_server(tmp_path):
    """Run the real app (CSRF on) in a background thread for Playwright tests.

    Yields the base URL, e.g. "http://127.0.0.1:54321".
    """
    flask_app = _make_app(tmp_path, csrf_enabled=True)
    server = make_server("127.0.0.1", 0, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        with flask_app.app_context():
            db.engine.dispose()
