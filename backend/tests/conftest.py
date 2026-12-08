"""Test setup. DB tests need TEST_DATABASE_URL + POSTGRES_ADMIN_URL (the compose `tests` service sets them);
without them those tests are skipped and the pure unit tests still run."""
from __future__ import annotations

import os

import pytest

MCP_TOKEN = "m" * 64
ADMIN_TOKEN = "a" * 64
os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://x:y@localhost/none"))
os.environ["MCP_BEARER_TOKEN"] = MCP_TOKEN
os.environ["ADMIN_TOKEN"] = ADMIN_TOKEN
os.environ.setdefault("SOURCES_FILE", "/srv/config/sources.yaml")
os.environ["HEARTBEAT_SECONDS"] = "1"
os.environ["POLL_JOBS_ENABLED"] = "false"   # never hit real sites from tests


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Any outbound HTTP not routed through mock_http fails loudly instead of reaching the internet."""
    import httpx

    def refuse(self, request, *a, **k):
        raise AssertionError(f"test tried to reach the real network: {request.url.host}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
for var in ("SERPAPI_API_KEY", "DUFFEL_API_KEY", "SEATS_AERO_API_KEY", "INBOX_IMAP_PASSWORD", "INBOX_IMAP_HOST",
            "INBOX_IMAP_USER", "REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET"):
    os.environ.pop(var, None)


@pytest.fixture(scope="session")
def database():
    test_url, admin_url = os.environ.get("TEST_DATABASE_URL"), os.environ.get("POSTGRES_ADMIN_URL")
    if not (test_url and admin_url):
        pytest.skip("no test database configured")
    from sqlalchemy import create_engine, text

    dbname = test_url.rsplit("/", 1)[1]
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{dbname}"'))
    yield test_url
    from app.database.session import get_engine
    get_engine().dispose()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)'))


def alembic(cmd: str, rev: str) -> None:
    from alembic import command
    from alembic.config import Config

    from app.database.migrations import ALEMBIC_INI
    cfg = Config(str(ALEMBIC_INI))
    getattr(command, cmd)(cfg, rev)


@pytest.fixture(scope="session")
def migrated(database):
    alembic("upgrade", "head")
    alembic("downgrade", "base")   # downgrade path works
    alembic("upgrade", "head")
    return database


@pytest.fixture(scope="module")
def client(migrated):
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture
def settings(monkeypatch):
    """Patch attributes on the cached Settings object for one test."""
    from app.core.config import get_settings
    s = get_settings()

    class _P:
        def set(self, name, value):
            monkeypatch.setattr(s, name, value)
    return _P()


@pytest.fixture
def mock_http(monkeypatch):
    """Route every outbound httpx call through a handler. Returns a list of seen requests."""
    import httpx

    from app.sources import http as http_mod
    http_mod.__dict__.setdefault("_real_http_client", http_mod.http_client)
    http_mod._robots.clear()
    seen: list = []

    def install(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)

        def factory():
            return httpx.Client(transport=httpx.MockTransport(wrapped), headers={"User-Agent": http_mod.USER_AGENT},
                                follow_redirects=True)
        import sys
        # Patch every loaded app module that imported http_client, so no test can reach the real network.
        for name, mod in list(sys.modules.items()):
            if name.startswith("app.") and getattr(mod, "http_client", None) is http_mod.__dict__.get("_real_http_client", http_mod.http_client):
                monkeypatch.setattr(mod, "http_client", factory)
        monkeypatch.setattr(http_mod, "http_client", factory)
        return seen
    return install
