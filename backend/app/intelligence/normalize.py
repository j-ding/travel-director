"""Normalize leads: resolve places, unify route keys, convert to USD, link cross-source duplicates.

Idempotent: safe to re-run on any lead (the backfill job does exactly that).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.intelligence import fx, places
from app.models import Lead, PriceObservation, Source
from app.sources.text import slug

DUPLICATE_WINDOW_DAYS = 7
DUPLICATE_PRICE_TOLERANCE = Decimal("0.05")   # +-5% of the canonical lead's USD price


def flight_route_key(origin: str, destination: str, cabin: str | None, trip: str | None) -> str:
    return f"flight:{origin}-{destination}:{cabin or 'economy'}:{trip or 'na'}"


def _fallback_key(d: dict, cabin: str | None) -> str | None:
    if d.get("origin_city") and d.get("destination_city"):
        return f"flight:{slug(d['origin_city'])}-{slug(d['destination_city'])}:{cabin}:{d.get('trip_type') or 'na'}"
    return None


def normalize_lead(db: Session, lead: Lead) -> Lead:
    d = dict(lead.details or {})
    if lead.kind == "flight":
        source = db.get(Source, lead.source_id) if lead.source_id else None
        origin_hint = d.get("origin_country") or ((source.config or {}).get("default_origin_country") if source else None)
        o = places.resolve(d.get("origin_city"), origin_hint)
        t = places.resolve(d.get("destination_city"), d.get("destination_country"))
        d["resolution"] = {"origin": o.as_dict(), "destination": t.as_dict()}
        lead.origin, lead.destination = o.code, t.code
        if o.code and t.code:
            lead.route_key = flight_route_key(o.code, t.code, lead.cabin, d.get("trip_type"))
        else:
            lead.route_key = _fallback_key(d, lead.cabin)

    if lead.price is not None and lead.currency and lead.currency != "USD":
        conv = fx.usd_factor(db, lead.currency)
        if conv:
            factor, day = conv
            lead.usd_amount = fx.to_usd(lead.price, factor)
            d["fx"] = {"rate": str(factor), "date": day.isoformat(), "source": "ECB reference rate"}
    elif lead.currency == "USD":
        lead.usd_amount = lead.price

    # Cost per mile: a ranking signal only (not a price baseline, not fed into the Deal Score).
    d.pop("distance_miles", None)
    d.pop("cents_per_mile", None)
    if lead.kind == "flight" and lead.origin and lead.destination and lead.usd_amount is not None:
        miles = places.distance_miles(lead.origin, lead.destination)
        if miles:
            trip_miles = miles * (2 if d.get("trip_type") == "rt" else 1)
            d["distance_miles"] = trip_miles
            d["cents_per_mile"] = round(float(lead.usd_amount) * 100 / trip_miles, 2)

    lead.details = d
    lead.normalized_at = datetime.now(timezone.utc)

    # Keep this lead's price observations on the same key and currency basis.
    values: dict = {}
    if lead.route_key:
        values["route_key"] = lead.route_key
    if lead.usd_amount is not None and "fx" in d:
        values.update(usd_amount=lead.usd_amount, fx_rate=Decimal(d["fx"]["rate"]),
                      fx_date=datetime.fromisoformat(d["fx"]["date"]).date())
    if values:
        db.execute(update(PriceObservation).where(PriceObservation.lead_id == lead.id).values(**values))

    link_duplicate(db, lead)
    return lead


def link_duplicate(db: Session, lead: Lead) -> None:
    """Point this lead at an earlier, still-canonical lead for the same route/cabin at ~the same price."""
    lead.canonical_lead_id = None
    if not lead.route_key or lead.usd_amount is None:
        return
    lo = lead.usd_amount * (1 - DUPLICATE_PRICE_TOLERANCE)
    hi = lead.usd_amount * (1 + DUPLICATE_PRICE_TOLERANCE)
    q = (select(Lead).where(Lead.id != lead.id, Lead.kind == lead.kind, Lead.route_key == lead.route_key,
                            Lead.canonical_lead_id.is_(None), Lead.status != "expired",
                            Lead.source_id != lead.source_id,
                            Lead.usd_amount.between(lo, hi),
                            Lead.last_seen_at >= datetime.now(timezone.utc) - timedelta(days=DUPLICATE_WINDOW_DAYS))
         .order_by(Lead.first_seen_at, Lead.id).limit(1))
    canonical = db.scalar(q)
    if canonical is not None and (canonical.first_seen_at, canonical.id) < (lead.first_seen_at, lead.id):
        lead.canonical_lead_id = canonical.id
