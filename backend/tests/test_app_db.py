"""Integration tests against a real Postgres: migrations, health, auth, registry sync, scheduler."""
import time

import pytest

from tests.conftest import ADMIN_TOKEN, MCP_TOKEN


def test_liveness(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_readiness_includes_scheduler_heartbeat(client):
    for _ in range(20):
        r = client.get("/health/ready")
        if r.status_code == 200:
            break
        time.sleep(0.5)
    body = r.json()
    assert r.status_code == 200, body
    assert body["checks"]["migrations"]["ok"]
    assert body["checks"]["scheduler"]["running"]


def test_mcp_requires_token(client):
    assert client.post("/mcp").status_code == 401
    assert client.post("/mcp", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/mcp", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).status_code == 401
    r = client.post("/mcp", headers={"Authorization": f"Bearer {MCP_TOKEN}"})
    assert r.status_code == 200 and r.json()["auth"] == "ok"


def test_admin_requires_admin_token(client):
    assert client.get("/admin/status").status_code == 401
    assert client.get("/admin/status", headers={"Authorization": f"Bearer {MCP_TOKEN}"}).status_code == 401
    r = client.get("/admin/status", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert r.status_code == 200
    assert r.json()["counts"]["sources_total"] >= 1


def test_sources_synced_and_gated(client):
    rows = client.get("/admin/sources", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}).json()
    by_id = {s["id"]: s for s in rows}
    assert by_id["the_flight_deal"]["enabled"] is True
    assert by_id["serpapi"]["enabled"] is False and by_id["serpapi"]["missing_credentials"] is True
    assert by_id["seats_aero"]["enabled"] is False


def test_reload_is_idempotent_and_audited(client):
    h = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    r = client.post("/admin/sources/reload", headers=h).json()
    assert r["added"] == 0 and r["retired"] == 0
    actions = [a["action"] for a in client.get("/admin/audit", headers=h).json()]
    assert "sources_reloaded" in actions and "source_added" in actions


def test_no_public_docs(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_profile_singleton(client):
    from sqlalchemy.exc import IntegrityError

    from app.database.session import get_sessionmaker
    from app.models import TravelerProfile
    with get_sessionmaker()() as db:
        db.add(TravelerProfile(id=1, data={"home_airport": "ATL"}))
        db.commit()
        db.add(TravelerProfile(id=2, data={}))
        with pytest.raises(IntegrityError):
            db.commit()
