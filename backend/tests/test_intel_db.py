"""Phase 4: normalization, FX, dedupe, history, scoring, verification, profile, maintenance."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.sources.base import LeadIn
from tests.conftest import ADMIN_TOKEN

H = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
ECB = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
<Cube><Cube time="{day}"><Cube currency="USD" rate="1.0800"/><Cube currency="GBP" rate="0.8500"/>
<Cube currency="CAD" rate="1.5000"/></Cube></Cube></gesmes:Envelope>"""


@pytest.fixture
def db(client):
    from app.database.session import get_sessionmaker
    with get_sessionmaker()() as s:
        yield s


_n = {"i": 0}


def make_lead(db, source_id: str, li: LeadIn):
    """Push a parsed lead through the real ingest path (raw item -> upsert -> normalize -> score)."""
    from app.models import Lead, RawItem
    from app.sources.ingest import _upsert_lead
    _n["i"] += 1
    raw = RawItem(source_id=source_id, content_hash=f"test-{datetime.now().timestamp()}-{_n['i']}", title=li.title)
    db.add(raw)
    db.flush()
    _upsert_lead(db, db.get(__import__("app.models", fromlist=["Source"]).Source, source_id), raw.id, li)
    db.commit()
    return db.scalar(select(Lead).where(Lead.raw_item_id == raw.id))


def flight(origin, dest, price, cabin="economy", country=None, currency="USD", trip="rt", **details):
    return LeadIn(kind="flight", title=f"{origin} to {dest} {price}", price=Decimal(str(price)), currency=currency,
                  cabin=cabin, origin_city=origin, destination_city=dest, destination_country=country,
                  trip_type=trip, details=details)


def test_airports_loaded_once(client, db):
    from app.intelligence.maintenance import load_airports
    from app.models import Airport
    assert db.scalar(select(func.count()).select_from(Airport)) > 3000
    assert db.get(Airport, "JFK").place_code == "NYC"
    assert load_airports(db)["loaded"] is False


def test_normalization_resolves_and_keys(client, db):
    lead = make_lead(db, "the_flight_deal", flight("New York", "Tokyo", 640, country="Japan"))
    assert (lead.origin, lead.destination, lead.route_key) == ("NYC", "TYO", "flight:NYC-TYO:economy:rt")
    assert lead.details["resolution"]["origin"]["airports"] == ["JFK", "EWR", "LGA"]
    from app.models import PriceObservation
    obs = db.scalar(select(PriceObservation).where(PriceObservation.lead_id == lead.id))
    assert obs.route_key == "flight:NYC-TYO:economy:rt" and obs.usd_amount == Decimal("640.00")
    # JFK-HND is ~6,7xx mi each way; 640 USD round trip is ~4.7 cents/mile.
    assert 13000 < lead.details["distance_miles"] < 14000 and 4 < lead.details["cents_per_mile"] < 5.5


def test_ambiguous_origin_keeps_city_key(client, db):
    lead = make_lead(db, "the_flight_deal", flight("Portland", "Reykjavik", 410, country="Iceland"))
    assert lead.origin is None and lead.destination == "REK"
    assert lead.route_key == "flight:portland-reykjavik:economy:rt"
    assert lead.details["resolution"]["origin"]["method"] == "ambiguous"
    assert "cents_per_mile" not in lead.details
    from app.models import Score
    sc = db.scalar(select(Score).where(Score.lead_id == lead.id))
    assert sc.inputs["opportunity"]["preference_fit"] == 4      # unresolved origin is not treated as neutral


def test_fx_conversion_after_refresh(client, db, mock_http):
    from app.intelligence.maintenance import refresh_fx_and_convert
    from app.models import Lead, PriceObservation
    lead = make_lead(db, "intelligence_inbox", flight("London", "Cape Town", 450, country="South Africa",
                                                      currency="GBP"))
    assert lead.usd_amount is None                      # no rates yet: never guessed
    assert db.scalar(select(func.count()).select_from(__import__("app.models", fromlist=["Score"]).Score)
                     .where(__import__("app.models", fromlist=["Score"]).Score.lead_id == lead.id)) == 0
    mock_http(lambda req: httpx.Response(200, text=ECB.format(day=date.today().isoformat())))
    out = refresh_fx_and_convert()
    assert out["currencies"] == 4 and out["converted"] >= 1
    db.expire_all()
    lead = db.get(Lead, lead.id)
    # 450 GBP * (1.08 / 0.85) = 571.76 USD
    assert lead.usd_amount == Decimal("571.76") and lead.details["fx"]["source"] == "ECB reference rate"
    obs = db.scalar(select(PriceObservation).where(PriceObservation.lead_id == lead.id))
    assert obs.usd_amount == Decimal("571.76") and obs.fx_date == date.today()


def test_stale_fx_not_used(client, db):
    from app.intelligence import fx
    from app.models import SystemState
    row = db.get(SystemState, fx.KEY)
    saved = dict(row.value)
    row.value = {**saved, "date": (date.today() - timedelta(days=30)).isoformat()}
    db.commit()
    assert fx.usd_factor(db, "GBP") is None and fx.usd_factor(db, "USD")[0] == 1
    row.value = saved
    db.commit()


def test_cross_source_duplicates_link_to_first(client, db):
    from app.models import Lead
    first = make_lead(db, "the_flight_deal", flight("Atlanta", "Rome", 540, country="Italy"))
    dupe = make_lead(db, "reddit_traveldeals", flight("Atlanta", "Rome", 552, country="Italy"))
    far = make_lead(db, "reddit_traveldeals", flight("Atlanta", "Rome", 700, country="Italy"))
    assert dupe.canonical_lead_id == first.id and far.canonical_lead_id is None
    listing = client.get("/admin/leads?limit=500", headers=H).json()
    ids = {l["id"]: l for l in listing}
    assert dupe.id not in ids and ids[first.id]["also_seen_in"] == ["reddit_traveldeals"]
    assert dupe.id in {l["id"] for l in client.get("/admin/leads?limit=500&include_duplicates=true", headers=H).json()}


def _seed_history(db, key, prices, estimate_range=None):
    from app.models import PriceObservation
    for i, p in enumerate(prices):
        db.add(PriceObservation(route_key=key, price=Decimal(p), currency="USD", usd_amount=Decimal(p),
                                verification_level="search_result",
                                observed_at=datetime.now(timezone.utc) - timedelta(days=i + 1)))
    if estimate_range:
        mid = Decimal(sum(estimate_range) / 2)
        db.add(PriceObservation(route_key=key, price=mid, currency="USD", usd_amount=mid, is_estimate=True,
                                verification_level="search_result", details={"range": estimate_range}))
    db.commit()


def test_history_and_scoring_use_real_baselines(client, db):
    from app.intelligence.history import route_history
    from app.models import Score
    key = "flight:ATL-TYO:business:rt"
    _seed_history(db, key, [4800, 5200, 5000, 4600, 5400, 4900], estimate_range=[4500, 6500])
    lead = make_lead(db, "the_flight_deal", flight("Atlanta", "Tokyo", 1500, cabin="business", country="Japan",
                                                   includes_taxes=True))
    assert lead.route_key == key
    h = route_history(db, key, {lead.id})
    assert h["median_90d"] == 4950.0 and h["samples"]["90d"] == 6 and h["google_typical_estimate"]["midpoint"] == 5500
    s = db.scalar(select(Score).where(Score.lead_id == lead.id))
    assert s.inputs["history"]["median_90d"] == 4950.0 and s.inputs["comparable_price"] == 5500.0
    assert "No historical data" not in " ".join(s.notes)
    assert float(s.drop_everything) <= 79 and any("Not independently verified" in n for n in s.notes)
    assert s.inputs["opportunity"]["preference_fit"] == 8          # ATL = default home airport

    thin = make_lead(db, "the_flight_deal", flight("Atlanta", "Seoul", 1600, cabin="business", country="South Korea"))
    ts = db.scalar(select(Score).where(Score.lead_id == thin.id))
    assert "history" not in ts.inputs or not ts.inputs["history"]   # < 5 samples: no baseline invented
    assert float(ts.deal) < float(s.deal)


FLIGHTS = lambda price: {"best_flights": [{"price": price, "total_duration": 900, "flights": [
    {"airline": "Example Air", "flight_number": "EX 7", "departure_airport": {"time": "a"},
     "arrival_airport": {"time": "b"}}]}], "price_insights": {}}


def test_verify_found_not_found_and_guards(client, db, settings, mock_http):
    from app.models import Lead, PriceObservation, Verification
    settings.set("serpapi_api_key", SecretStr("serp-test-key-abcdef"))
    settings.set("serpapi_monthly_budget", 1000)
    prices = {"v": 1490}
    seen = mock_http(lambda req: httpx.Response(200, json={}) if req.url.path == "/account.json"
                     else httpx.Response(200, json=FLIGHTS(prices["v"])))
    lead = make_lead(db, "the_flight_deal", flight("New York", "Osaka", 1500, cabin="business", country="Japan"))

    assert client.post(f"/admin/leads/{lead.id}/verify", headers=H,
                       json={"outbound_date": "2099-04-01"}).status_code == 422      # rt needs return date
    r = client.post(f"/admin/leads/{lead.id}/verify", headers=H,
                    json={"outbound_date": "2099-04-01", "return_date": "2099-04-12"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["found"] and out["verification_level"] == "search_result" and out["notes"].startswith("FOUND")
    search = [q for q in seen if q.url.path == "/search.json"][-1]
    assert search.url.params["departure_id"] == "JFK,EWR,LGA" and search.url.params["arrival_id"] == "KIX,ITM,UKB"
    assert search.url.params["travel_class"] == "3"
    db.expire_all()
    assert db.get(Lead, lead.id).verification_level == "search_result"
    assert db.scalar(select(func.count()).select_from(PriceObservation).where(PriceObservation.lead_id == lead.id,
                     PriceObservation.verification_level == "search_result")) == 1

    detail = client.get(f"/admin/leads/{lead.id}", headers=H).json()
    assert detail["freshness"]["stale"] is False and detail["verifications"][0]["found"] is True

    # Age the check past 6 h: the next score is flagged stale.
    db.execute(update(Verification).where(Verification.lead_id == lead.id)
               .values(checked_at=datetime.now(timezone.utc) - timedelta(hours=7)))
    db.commit()
    from app.intelligence.scoring import build_input
    assert build_input(db, db.get(Lead, lead.id)).get("verification_stale") is True

    other = make_lead(db, "the_flight_deal", flight("Boston", "Lisbon", 400, country="Portugal"))
    prices["v"] = 690
    out2 = client.post(f"/admin/leads/{other.id}/verify", headers=H,
                       json={"outbound_date": "2099-05-01", "return_date": "2099-05-09"}).json()
    assert out2["found"] is False and out2["notes"].startswith("NOT FOUND") and out2["verification_level"] == "advertised"

    amb = make_lead(db, "the_flight_deal", flight("Portland", "Dublin", 450, country="Ireland"))
    bad = client.post(f"/admin/leads/{amb.id}/verify", headers=H,
                      json={"outbound_date": "2099-05-01", "return_date": "2099-05-09"})
    assert bad.status_code == 422 and "not resolved" in bad.text


def test_worth_verifying_ranks_unverified_resolved(client, db):
    rows = client.get("/admin/leads/worth-verifying?limit=50", headers=H).json()
    assert rows and all(r["verification_level"] == "advertised" and r["origin"] and r["destination"] for r in rows)
    keys = [(-r["score"]["drop_everything"], r["cents_per_mile"] if r["cents_per_mile"] is not None else 1e9)
            for r in rows]
    assert keys == sorted(keys)


def test_profile_defaults_update_and_guard(client, db):
    p = client.get("/admin/profile", headers=H).json()
    assert p["home_airport"] == "ATL" and p["travelers"] == "unknown"
    p2 = client.patch("/admin/profile", headers=H, json={"avoid": ["overnight_layovers"]}).json()
    assert p2["avoid"] == ["overnight_layovers"] and p2["home_airport"] == "ATL"
    assert client.patch("/admin/profile", headers=H, json={"card_number": "4111"}).status_code == 422
    assert client.patch("/admin/profile", headers=H, json={"loyalty": {"united_password": "x"}}).status_code == 422
    audit = client.get("/admin/audit", headers=H).json()
    assert any(a["action"] == "profile_updated" for a in audit)


def test_maintenance_expires_and_backfills(client, db):
    from app.intelligence.maintenance import daily_maintenance
    from app.models import Lead
    old = make_lead(db, "the_flight_deal", flight("Miami", "Lima", 300, country="Peru"))
    fresh = make_lead(db, "the_flight_deal", flight("Miami", "Bogota", 250, country="Colombia"))
    db.execute(update(Lead).where(Lead.id == old.id).values(last_seen_at=datetime.now(timezone.utc) - timedelta(days=20)))
    db.execute(update(Lead).where(Lead.id == fresh.id).values(normalized_at=None, origin=None, route_key=None))
    db.commit()
    out = daily_maintenance()
    assert out["expired"] >= 1 and out["normalized"] >= 1
    db.expire_all()
    assert db.get(Lead, old.id).status == "expired"
    f = db.get(Lead, fresh.id)
    assert f.origin == "MIA" and f.route_key == "flight:MIA-BOG:economy:rt"
