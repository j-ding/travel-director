"""Phase 5: Trip Architect and alternatives."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete

from tests.conftest import ADMIN_TOKEN
from tests.test_intel_db import _seed_history, flight, make_lead

H = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.fixture
def db(client):
    from app.database.session import get_sessionmaker
    with get_sessionmaker()() as s:
        yield s


@pytest.fixture
def fresh_quota(db, settings):
    from app.models import SystemState
    from app.providers.serpapi import _month_key
    db.execute(delete(SystemState).where(SystemState.key == _month_key()))
    db.commit()
    settings.set("serpapi_api_key", SecretStr("serp-test-key-abcdef"))
    settings.set("serpapi_monthly_budget", 100)


def _seed_hotels(db, query, nights, totals, adults=1):
    from app.models import PriceObservation
    for i, t in enumerate(totals):
        db.add(PriceObservation(route_key=f"hotel:test-{query}-{i}", price=Decimal(t), currency="USD",
                                usd_amount=Decimal(t), verification_level="search_result",
                                details={"query": query, "nights": nights, "adults": adults}))
    db.commit()


def test_home_trip_without_quota_uses_cache_and_lists_unpriced(client, db):
    lead = make_lead(db, "the_flight_deal", flight("Atlanta", "Porto", 500, country="Portugal",
                                                   fares=[{"label": "Basic Economy", "price": "500", "basic_economy": True}],
                                                   basic_economy_only=True))
    _seed_hotels(db, "hotels in Porto, Portugal", 7, [700, 840, 980])
    r = client.post("/admin/trips", headers=H, json={"lead_id": lead.id, "outbound_date": "2099-06-01",
                                                     "return_date": "2099-06-08"})
    assert r.status_code == 200, r.text
    t = r.json()
    kinds = {c["kind"]: c for c in t["components"]}
    assert set(kinds) == {"flight", "hotel"}                                   # home origin: no positioning
    assert kinds["flight"]["price"] == "500.00" and kinds["flight"]["verification_level"] == "advertised"
    assert kinds["hotel"]["price"] == "840.00" and kinds["hotel"]["is_estimate"]
    assert t["confirmed_total"] == "0.00" and t["estimated_total"] == "1340.00" and t["quota_spent"] == 0
    items = {u["item"] for u in t["unpriced"]}
    assert {"checked bags / seat selection", "airport transfers / ground transport"} <= items
    assert "INCOMPLETE" not in t["summary"] and "unpriced" in t["summary"]
    assert "Party size unknown" in t["notes"]
    assert client.get(f"/admin/trips/{t['id']}", headers=H).json()["summary"] == t["summary"]


def test_positioning_from_history_and_incomplete_without_dates(client, db):
    _seed_history(db, "flight:ATL-CHI:economy:rt", [200, 220, 240, 260, 280])
    lead = make_lead(db, "the_flight_deal", flight("Chicago", "Athens", 600, country="Greece"))
    t = client.post("/admin/trips", headers=H, json={"lead_id": lead.id, "travelers": 2}).json()
    kinds = {c["kind"]: c for c in t["components"]}
    assert kinds["flight"]["price"] == "1200.00"
    pos = kinds["positioning"]
    assert pos["price"] == "480.00" and pos["is_estimate"] and pos["verification_level"] == "unverified"
    assert "90-day median" in pos["details"]["basis"]
    assert "INCOMPLETE" in t["summary"]                                         # hotel can't be priced w/o dates
    assert any(u["item"] == "overnight at positioning city" for u in t["unpriced"])


def test_unresolved_origin_positioning_is_unpriced(client, db):
    lead = make_lead(db, "the_flight_deal", flight("Portland", "Athens", 520, country="Greece"))
    t = client.post("/admin/trips", headers=H, json={"lead_id": lead.id}).json()
    assert any(u["item"] == "positioning flight" and "not resolved" in u["reason"] for u in t["unpriced"])
    assert "INCOMPLETE" in t["summary"]


def test_alternatives_rank_by_total_from_home(client, db):
    home = make_lead(db, "reddit_traveldeals", flight("Atlanta", "Athens", 900, country="Greece"))
    chi = next(l for l in client.get("/admin/leads?limit=500", headers=H).json()
               if l["route_key"] == "flight:CHI-ATH:economy:rt")
    alt = client.get(f"/admin/leads/{home.id}/alternatives", headers=H).json()
    opts = alt["options"]
    assert opts[0]["lead_id"] == chi["id"] and opts[0]["total_from_home_per_person"] == 840.0   # 600 + 240
    assert next(o for o in opts if o["lead_id"] == home.id)["total_from_home_per_person"] == 900.0
    assert opts[-1]["total_from_home_per_person"] is None                       # Portland: positioning unknown


def test_full_quota_trip_compares_dates_and_confirms(client, db, mock_http, fresh_quota):
    lead = make_lead(db, "the_flight_deal", flight("Boston", "Vienna", 1800, cabin="business", country="Austria"))

    def handler(req: httpx.Request):
        p = req.url.params
        if req.url.path == "/account.json":
            return httpx.Response(200, json={})
        if p["engine"] == "google_hotels":
            assert p["check_in_date"] == "2099-07-08" and p["hotel_class"] == "4,5" and p["adults"] == "1"
            return httpx.Response(200, json={"properties": [{"name": n, "total_rate": {"extracted_lowest": t}}
                                                            for n, t in (("A", 1000), ("B", 1400), ("C", 2000))]})
        if p["departure_id"] == "ATL":
            assert p["arrival_id"] == "BOS" and p["outbound_date"] == "2099-07-07" and p["travel_class"] == "1"
            return httpx.Response(200, json={"best_flights": [{"price": 210, "flights": []}]})
        price = {"2099-07-01": 1900, "2099-07-08": 1750}[p["outbound_date"]]
        return httpx.Response(200, json={"best_flights": [{"price": price, "flights": []}]})
    seen = mock_http(handler)

    r = client.post("/admin/trips", headers=H, json={
        "lead_id": lead.id, "outbound_date": "2099-07-01", "return_date": "2099-07-08", "hotel_class": [4, 5],
        "spend_quota": True, "alt_dates": [{"outbound_date": "2099-07-08", "return_date": "2099-07-15"}]})
    assert r.status_code == 200, r.text
    t = r.json()
    assert t["quota_spent"] == 4 and len([q for q in seen if q.url.path == "/search.json"]) == 4
    kinds = {c["kind"]: c for c in t["components"]}
    main = kinds["flight"]
    assert main["price"] == "1750.00" and not main["is_estimate"] and main["verification_level"] == "search_result"
    assert [d["price"] for d in main["details"]["dates_compared"]] == [1900, 1750]
    assert str(t["start_date"]) == "2099-07-08"
    assert kinds["positioning"]["price"] == "210.00" and not kinds["positioning"]["is_estimate"]
    assert kinds["hotel"]["price"] == "1400.00" and kinds["hotel"]["is_estimate"]
    assert t["confirmed_total"] == "1960.00" and t["estimated_total"] == "1400.00"
    assert "~$3,360.00" in t["summary"]


def test_quota_checked_before_any_spend(client, db, mock_http, fresh_quota, settings):
    settings.set("serpapi_monthly_budget", 2)
    seen = mock_http(lambda req: httpx.Response(200, json={}))
    lead = make_lead(db, "the_flight_deal", flight("Boston", "Prague", 700, country="Czechia"))
    r = client.post("/admin/trips", headers=H, json={"lead_id": lead.id, "outbound_date": "2099-08-01",
                                                     "return_date": "2099-08-08", "spend_quota": True})
    assert r.status_code == 429 and "needs 3" in r.text and seen == []


def test_trip_guards(client, db):
    from app.sources.base import LeadIn
    hotel = make_lead(db, "intelligence_inbox", LeadIn(kind="hotel", title="Villa from $500 per night",
                                                       price=Decimal("500"), currency="USD"))
    assert client.post("/admin/trips", headers=H, json={"lead_id": hotel.id}).status_code == 422
    a = make_lead(db, "the_flight_deal", flight("Atlanta", "Madrid", 610, country="Spain"))
    b = make_lead(db, "reddit_traveldeals", flight("Atlanta", "Madrid", 615, country="Spain"))
    assert b.canonical_lead_id == a.id
    assert client.post("/admin/trips", headers=H, json={"lead_id": b.id}).status_code == 422
    assert client.post("/admin/trips", headers=H, json={"lead_id": a.id, "outbound_date": "2099-01-01"}).status_code == 422
    assert client.post("/admin/trips", headers=H, json={"lead_id": a.id, "outbound_date": "2001-01-01",
                                                        "return_date": "2001-01-05"}).status_code == 422
    assert len(client.get("/admin/trips", headers=H).json()) >= 4
