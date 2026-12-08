"""SerpApi (Google Flights / Google Hotels). On demand only; every search spends monthly quota.

Quota: a hard local cap (SERPAPI_MONTHLY_BUDGET, default 250 = free plan) counted per calendar month
in system_state, reserved *before* the call and never refunded (conservative). SerpApi's free
account endpoint is also checked when reachable, and the lower of the two limits wins.
The API key travels only as a query parameter to serpapi.com and never appears in errors or logs.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import AuditLog, PriceObservation, SystemState
from app.sources.http import http_client
from app.sources.text import slug

log = logging.getLogger(__name__)
BASE = "https://serpapi.com"
CABIN_CODES = {"economy": 1, "premium_economy": 2, "business": 3, "first": 4}


class ProviderNotConfigured(Exception):
    pass


class QuotaExceeded(Exception):
    pass


class ProviderError(Exception):
    pass


def _key() -> str:
    k = get_settings().serpapi_api_key
    if not (k and k.get_secret_value()):
        raise ProviderNotConfigured("SERPAPI_API_KEY is not set")
    return k.get_secret_value()


def _month_key() -> str:
    return "quota:serpapi:" + datetime.now(timezone.utc).strftime("%Y-%m")


def _get_json(client: httpx.Client, path: str, params: dict) -> dict:
    try:
        r = client.get(BASE + path, params={**params, "api_key": _key()})
    except httpx.HTTPError as exc:
        raise ProviderError(f"SerpApi unreachable: {type(exc).__name__}") from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400 or body.get("error"):
        raise ProviderError(f"SerpApi HTTP {r.status_code}: {str(body.get('error', 'no detail'))[:300]}")
    return body


def account_status() -> dict | None:
    """Free call (doesn't count against quota). None if unavailable."""
    try:
        with http_client() as c:
            a = _get_json(c, "/account.json", {})
    except (ProviderError, ProviderNotConfigured):
        return None
    return {k: a.get(k) for k in ("plan_name", "searches_per_month", "this_month_usage",
                                  "plan_searches_left", "total_searches_left") if k in a}


def quota_status(db: Session, with_account: bool = True) -> dict:
    budget = get_settings().serpapi_monthly_budget
    row = db.scalar(select(SystemState).where(SystemState.key == _month_key()))
    used = int(row.value.get("used", 0)) if row else 0
    out = {"month": _month_key()[-7:], "used": used, "budget": budget, "remaining": max(0, budget - used)}
    if with_account:
        acct = account_status()
        out["account"] = acct
        if acct and isinstance(acct.get("total_searches_left"), int):
            out["remaining"] = min(out["remaining"], acct["total_searches_left"])
    return out


def reserve(db: Session, n: int = 1) -> int:
    """Atomically reserve n searches; returns remaining after reservation. Raises QuotaExceeded."""
    budget = get_settings().serpapi_monthly_budget
    key = _month_key()
    db.execute(insert(SystemState).values(key=key, value={"used": 0}).on_conflict_do_nothing())
    row = db.scalar(select(SystemState).where(SystemState.key == key).with_for_update())
    used = int(row.value.get("used", 0))
    if used + n > budget:
        db.rollback()
        raise QuotaExceeded(f"SerpApi monthly budget reached ({used}/{budget}); resets next month")
    row.value = {**row.value, "used": used + n}
    db.commit()
    return budget - used - n


def _summ_flight(opt: dict) -> dict:
    legs = opt.get("flights") or []
    return {
        "price": opt.get("price"),
        "airlines": sorted({l.get("airline") for l in legs if l.get("airline")}),
        "flight_numbers": [l.get("flight_number") for l in legs],
        "stops": max(0, len(legs) - 1),
        "total_duration_min": opt.get("total_duration"),
        "overnight_layover": any(l.get("overnight") for l in opt.get("layovers") or []),
        "departs": (legs[0].get("departure_airport") or {}).get("time") if legs else None,
        "arrives": (legs[-1].get("arrival_airport") or {}).get("time") if legs else None,
        "cabin": legs[0].get("travel_class") if legs else None,
    }


def search_flights(db: Session, origin: str, destination: str, outbound_date: date, return_date: date | None,
                   cabin: str = "economy", adults: int = 1, currency: str = "USD", lead_id: int | None = None) -> dict:
    """origin/destination: airport or metro code. Metros search all their airports (NYC -> JFK,EWR,LGA)."""
    from app.intelligence.places import airports_for, place_code
    o_aps, d_aps = airports_for(origin) or [origin.upper()], airports_for(destination) or [destination.upper()]
    origin, destination = place_code(origin), place_code(destination)
    _key()
    remaining = reserve(db)
    params = {"engine": "google_flights", "departure_id": ",".join(o_aps), "arrival_id": ",".join(d_aps),
              "outbound_date": outbound_date.isoformat(), "type": 1 if return_date else 2,
              "travel_class": CABIN_CODES[cabin], "adults": adults, "currency": currency, "hl": "en", "gl": "us"}
    if return_date:
        params["return_date"] = return_date.isoformat()
    with http_client() as c:
        body = _get_json(c, "/search.json", params)
    options = [_summ_flight(o) for o in (body.get("best_flights") or []) + (body.get("other_flights") or [])]
    options = sorted((o for o in options if isinstance(o["price"], (int, float))), key=lambda o: o["price"])
    insights = body.get("price_insights") or {}
    checked_at = datetime.now(timezone.utc)
    trip = "rt" if return_date else "ow"
    route_key = f"flight:{origin}-{destination}:{cabin}:{trip}"
    meta = {"provider": "serpapi_google_flights", "adults": adults,
            "google_flights_url": (body.get("search_metadata") or {}).get("google_flights_url")}
    if options and adults == 1:   # history is kept per person; multi-adult totals are returned but not recorded
        db.add(PriceObservation(lead_id=lead_id, route_key=route_key, price=Decimal(str(options[0]["price"])), currency=currency,
                                usd_amount=Decimal(str(options[0]["price"])) if currency == "USD" else None,
                                verification_level="search_result", depart_date=outbound_date,
                                return_date=return_date, details=meta))
        rng = insights.get("typical_price_range")
        if isinstance(rng, list) and len(rng) == 2 and all(isinstance(x, (int, float)) for x in rng):
            mid = Decimal(str((rng[0] + rng[1]) / 2)).quantize(Decimal("0.01"))
            db.add(PriceObservation(route_key=route_key, price=mid, currency=currency,
                                    usd_amount=mid if currency == "USD" else None, verification_level="search_result",
                                    is_estimate=True, depart_date=outbound_date, return_date=return_date,
                                    details={**meta, "estimate": "google_typical_price_range_midpoint", "range": rng}))
    db.add(AuditLog(actor="admin", action="serpapi_search", entity="route", entity_id=route_key[:64],
                    details={"engine": "google_flights", "results": len(options)}))
    db.commit()
    return {
        "searched_airports": {"origin": o_aps, "destination": d_aps},
        "verification_level": "search_result", "checked_at": checked_at.isoformat(), "checked_via": "google_flights (SerpApi)",
        "route_key": route_key, "currency": currency, "adults": adults,
        "price_note": "Google Flights prices for the whole search party as returned; taxes included per Google",
        "options": options[:8],
        "price_insights": {k: insights.get(k) for k in ("lowest_price", "price_level", "typical_price_range")},
        "google_flights_url": meta["google_flights_url"],
        "quota": {"spent": 1, "remaining": remaining},
    }


def search_hotels(db: Session, q: str, check_in: date, check_out: date, adults: int = 2, currency: str = "USD",
                  hotel_class: list[int] | None = None) -> dict:
    _key()
    remaining = reserve(db)
    params = {"engine": "google_hotels", "q": q, "check_in_date": check_in.isoformat(),
              "check_out_date": check_out.isoformat(), "adults": adults, "currency": currency, "hl": "en", "gl": "us"}
    if hotel_class:
        params["hotel_class"] = ",".join(str(c) for c in sorted(hotel_class))
    with http_client() as c:
        body = _get_json(c, "/search.json", params)
    nights = (check_out - check_in).days
    results = []
    for p in (body.get("properties") or [])[:15]:
        per_night = (p.get("rate_per_night") or {}).get("extracted_lowest")
        total = (p.get("total_rate") or {}).get("extracted_lowest")
        results.append({"name": p.get("name"), "hotel_class": p.get("extracted_hotel_class"),
                        "rating": p.get("overall_rating"), "reviews": p.get("reviews"),
                        "per_night": per_night, "total": total, "link": p.get("link")})
        if isinstance(total, (int, float)) and p.get("name"):
            db.add(PriceObservation(route_key=f"hotel:{slug(p['name'])[:100]}", price=Decimal(str(total)),
                                    currency=currency, usd_amount=Decimal(str(total)) if currency == "USD" else None,
                                    verification_level="search_result", depart_date=check_in, return_date=check_out,
                                    details={"provider": "serpapi_google_hotels", "nights": nights,
                                             "adults": adults, "query": q[:200]}))
    db.add(AuditLog(actor="admin", action="serpapi_search", entity="hotel_query", entity_id=q[:64],
                    details={"engine": "google_hotels", "results": len(results)}))
    db.commit()
    return {"verification_level": "search_result", "checked_at": datetime.now(timezone.utc).isoformat(),
            "checked_via": "google_hotels (SerpApi)", "nights": nights, "adults": adults, "currency": currency,
            "price_note": "Totals as shown by Google Hotels; resort fees may be excluded, confirm at checkout",
            "properties": results, "quota": {"spent": 1, "remaining": remaining}}
