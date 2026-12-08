"""Trip Architect: turn a lead into a complete, costed trip from the traveler's home.

Pricing ladder per component (never invented):
  1. live search on the user's dates (only with spend_quota=true; each search costs 1 SerpApi credit)
  2. our own route history median (>= 5 samples)  -> estimate
  3. Google's typical-price estimate for the route  -> estimate
  4. otherwise UNPRICED (listed, excluded from totals, and the total is marked incomplete)
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.intelligence import places
from app.intelligence.history import route_history
from app.intelligence.normalize import flight_route_key
from app.intelligence.profile import get_profile
from app.intelligence.scoring import freshness
from app.models import AuditLog, Lead, PriceObservation, Trip, TripComponent
from app.providers import serpapi

CONFIRMED_LEVELS = {"search_result", "live_checkout", "confirmed_bookable"}
MAX_DATE_OPTIONS = 3
HOTEL_CACHE_DAYS = 30


class TripError(Exception):
    pass


def _q(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


def positioning_estimate(db: Session, home: str, origin: str) -> dict | None:
    """History-only estimate of a round trip home->origin, per person, economy. No quota spent."""
    key = flight_route_key(home, origin, "economy", "rt")
    h = route_history(db, key)
    for field, label in (("median_90d", "90-day median"), ("median_365d", "365-day median")):
        if h[field]:
            return {"price": h[field], "basis": f"route history {label} ({h['samples']['365d']} samples)",
                    "route_key": key, "level": "unverified", "is_estimate": True}
    g = h["google_typical_estimate"]
    if g:
        return {"price": g["midpoint"], "basis": f"Google typical price midpoint (estimate, seen {g['observed_at'][:10]})",
                "route_key": key, "level": "unverified", "is_estimate": True}
    return None


def _cached_hotel_totals(db: Session, query: str, nights: int, adults: int) -> list[float]:
    since = datetime.now(timezone.utc) - timedelta(days=HOTEL_CACHE_DAYS)
    rows = db.scalars(select(PriceObservation).where(PriceObservation.route_key.like("hotel:%"),
                                                     PriceObservation.observed_at >= since,
                                                     PriceObservation.usd_amount.is_not(None))).all()
    out = []
    for r in rows:
        d = r.details or {}
        if d.get("query", "").lower() == query.lower() and d.get("adults") == adults and d.get("nights"):
            out.append(float(r.usd_amount) / d["nights"] * nights)   # scale per-night to this stay
    return out


def build_trip(db: Session, lead_id: int, outbound_date: date | None = None, return_date: date | None = None,
               travelers: int | None = None, hotel_class: list[int] | None = None, spend_quota: bool = False,
               alt_dates: list[tuple[date, date | None]] | None = None) -> dict:
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise TripError("unknown lead")
    if lead.canonical_lead_id:
        raise TripError(f"lead duplicates #{lead.canonical_lead_id}; build the trip from that one")
    if lead.kind != "flight":
        raise TripError("Trip Architect currently starts from flight leads")
    if not lead.destination:
        raise TripError("destination not resolved to an airport; see details.resolution")
    d = lead.details or {}
    trip_type = d.get("trip_type")
    if trip_type == "rt" and outbound_date and not return_date:
        raise TripError("roundtrip fare: return_date is required when dates are given")

    profile = get_profile(db)
    home = places.place_code(str(profile.get("home_airport", "ATL")))
    notes: list[str] = []
    if travelers is None:
        travelers = profile["travelers"] if isinstance(profile.get("travelers"), int) else 1
        if not isinstance(profile.get("travelers"), int):
            notes.append("Party size unknown: priced for 1 traveler (prices are per person).")
    date_pairs = ([(outbound_date, return_date)] if outbound_date else []) + list(alt_dates or [])
    date_pairs = date_pairs[:MAX_DATE_OPTIONS]
    needs_positioning = lead.origin != home
    nights = (date_pairs[0][1] - date_pairs[0][0]).days if date_pairs and date_pairs[0][1] else None

    # Quota plan: check up front so a trip never half-spends.
    planned = 0
    if spend_quota:
        planned = len(date_pairs) + (1 if needs_positioning and lead.origin and date_pairs else 0) + \
                  (1 if date_pairs and nights else 0)
        if planned:
            remaining = serpapi.quota_status(db, with_account=False)["remaining"]
            if remaining < planned:
                raise serpapi.QuotaExceeded(f"trip needs {planned} SerpApi searches; {remaining} left this month")
    spent = 0
    components: list[TripComponent] = []
    unpriced: list[dict] = []

    # 1) Main flight
    main = TripComponent(kind="flight", position=0,
                         description=f"{lead.origin or d.get('origin_city')} -> {lead.destination} "
                                     f"{lead.cabin or 'economy'} ({'round trip' if trip_type == 'rt' else 'one way' if trip_type == 'ow' else 'trip type unknown'})",
                         url=lead.url)
    chosen_dates = date_pairs[0] if date_pairs else (None, None)
    if spend_quota and date_pairs and lead.origin:
        options = []
        for out_d, ret_d in date_pairs:
            res = serpapi.search_flights(db, lead.origin, lead.destination, out_d, ret_d, lead.cabin or "economy",
                                         adults=1, currency="USD", lead_id=lead.id)
            spent += 1
            if res["options"]:
                options.append((res["options"][0]["price"], out_d, ret_d, res.get("google_flights_url")))
        if options:
            price, out_d, ret_d, url = min(options, key=lambda o: o[0])
            chosen_dates = (out_d, ret_d)
            main.price, main.is_estimate, main.verification_level = _q(price * travelers), False, "search_result"
            main.url = url or main.url
            main.details = {"per_person": price, "basis": "Google Flights lowest on chosen dates",
                            "dates_compared": [{"outbound": str(o[1]), "return": str(o[2]) if o[2] else None,
                                                "price": o[0]} for o in options],
                            "advertised_per_person": float(lead.usd_amount) if lead.usd_amount else None}
            nights = (ret_d - out_d).days if ret_d else nights
        else:
            notes.append("No itineraries found on the requested dates; advertised price used instead.")
    if main.price is None:
        if lead.usd_amount is not None:
            fresh = freshness(db, lead)
            main.price, main.is_estimate = _q(lead.usd_amount * travelers), lead.verification_level not in CONFIRMED_LEVELS
            main.verification_level = lead.verification_level
            main.details = {"per_person": float(lead.usd_amount), "basis": f"{lead.verification_level} price",
                            "stale": fresh.get("stale")}
            if fresh.get("stale"):
                notes.append("Main-flight verification is stale: re-check before booking.")
        else:
            unpriced.append({"item": "main flight", "reason": "no USD price (FX pending)"})
    main.currency = "USD"
    components.append(main)
    if d.get("basic_economy_only") or any((f or {}).get("basic_economy") for f in d.get("fares", [])):
        unpriced.append({"item": "checked bags / seat selection",
                         "reason": "advertised fare may be Basic Economy; see details.fares"})

    # 2) Positioning from home
    if needs_positioning:
        pos = TripComponent(kind="positioning", position=1, currency="USD",
                            description=f"Positioning {home} <-> {lead.origin or d.get('origin_city')} (economy round trip)")
        if not lead.origin:
            unpriced.append({"item": "positioning flight", "reason": "deal origin not resolved to an airport"})
            pos = None
        else:
            est = None
            if spend_quota and chosen_dates[0]:
                p_out = chosen_dates[0] - timedelta(days=1)
                p_ret = (chosen_dates[1] + timedelta(days=1)) if chosen_dates[1] else None
                res = serpapi.search_flights(db, home, lead.origin, p_out, p_ret, "economy", adults=1, currency="USD")
                spent += 1
                if res["options"]:
                    est = {"price": res["options"][0]["price"], "level": "search_result", "is_estimate": False,
                           "basis": f"Google Flights lowest, {p_out} / {p_ret} (1-day buffer each way)"}
            est = est or positioning_estimate(db, home, lead.origin)
            if est:
                pos.price, pos.is_estimate, pos.verification_level = _q(est["price"] * travelers), est["is_estimate"], est["level"]
                pos.details = {"per_person": est["price"], "basis": est["basis"]}
            else:
                unpriced.append({"item": "positioning flight", "reason": f"no history or estimate for {home}-{lead.origin}"})
                pos = None
        if pos:
            components.append(pos)
        unpriced.append({"item": "overnight at positioning city",
                         "reason": "1-day buffer before an international departure is recommended; not priced"})

    # 3) Hotel at destination
    dest_city = d.get("destination_city") or lead.destination
    if nights:
        q = f"hotels in {dest_city}" + (f", {d['destination_country']}" if d.get("destination_country") else "")
        hotel = TripComponent(kind="hotel", position=2, currency="USD",
                              description=f"{nights} nights in {dest_city}"
                                          + (f" ({'/'.join(map(str, hotel_class))}-star)" if hotel_class else ""))
        if spend_quota and chosen_dates[0] and chosen_dates[1]:
            res = serpapi.search_hotels(db, q, chosen_dates[0], chosen_dates[1], adults=travelers, currency="USD",
                                        hotel_class=hotel_class)
            spent += 1
            totals = [p["total"] for p in res["properties"] if isinstance(p.get("total"), (int, float))]
            if totals:
                hotel.price, hotel.is_estimate, hotel.verification_level = _q(median(totals)), True, "search_result"
                hotel.details = {"basis": f"median of {len(totals)} Google Hotels totals", "query": q,
                                 "examples": res["properties"][:3]}
        if hotel.price is None:
            cached = _cached_hotel_totals(db, q, nights, travelers)
            if cached:
                hotel.price, hotel.is_estimate, hotel.verification_level = _q(median(cached)), True, "search_result"
                hotel.details = {"basis": f"median of {len(cached)} cached Google Hotels totals (<= {HOTEL_CACHE_DAYS} days old)",
                                 "query": q}
        if hotel.price is not None:
            hotel.details["note"] = "Resort/destination fees may be excluded; confirm at checkout."
            if travelers > 2:
                hotel.details["note"] += f" Priced as one booking for {travelers} adults; more rooms may be needed."
            components.append(hotel)
        else:
            unpriced.append({"item": "hotel", "reason": "no cached hotel prices; rebuild with dates and spend_quota=true"})
    else:
        unpriced.append({"item": "hotel", "reason": "trip length unknown: give outbound and return dates"})

    unpriced.append({"item": "airport transfers / ground transport", "reason": "no data source; not estimated"})

    confirmed = sum((c.price for c in components if c.price is not None and not c.is_estimate
                     and c.verification_level in CONFIRMED_LEVELS), Decimal("0"))
    estimated = sum((c.price for c in components if c.price is not None and (c.is_estimate
                     or c.verification_level not in CONFIRMED_LEVELS)), Decimal("0"))
    trip = Trip(title=f"{dest_city} via {lead.origin or d.get('origin_city')} ({lead.cabin or 'economy'})",
                lead_id=lead.id, travelers=travelers, start_date=chosen_dates[0], end_date=chosen_dates[1],
                confirmed_total=_q(confirmed), estimated_total=_q(estimated), currency="USD",
                notes=" ".join(notes) or None,
                details={"home": home, "unpriced": unpriced, "quota_spent": spent, "spend_quota": spend_quota,
                         "complete": not any(u["item"] in ("main flight", "hotel", "positioning flight") for u in unpriced)})
    trip.components = components
    db.add(trip)
    db.add(AuditLog(actor="admin", action="trip_built", entity="lead", entity_id=str(lead.id),
                    details={"quota_spent": spent}))
    db.commit()
    return trip_dict(trip)


def trip_dict(t: Trip) -> dict:
    total = (t.confirmed_total or 0) + (t.estimated_total or 0)
    det = t.details or {}
    summary = f"confirmed ${t.confirmed_total:,.2f} + estimated ${t.estimated_total:,.2f} = ~${total:,.2f}"
    if not det.get("complete"):
        summary += " (INCOMPLETE: see unpriced)"
    elif det.get("unpriced"):
        summary += f" (+ {len(det['unpriced'])} unpriced item(s))"
    return {"id": t.id, "title": t.title, "lead_id": t.lead_id, "travelers": t.travelers,
            "start_date": t.start_date, "end_date": t.end_date, "currency": t.currency,
            "confirmed_total": t.confirmed_total, "estimated_total": t.estimated_total, "summary": summary,
            "components": [{"kind": c.kind, "description": c.description, "price": c.price, "is_estimate": c.is_estimate,
                            "verification_level": c.verification_level, "url": c.url, "details": c.details}
                           for c in t.components],
            "unpriced": det.get("unpriced", []), "notes": t.notes, "quota_spent": det.get("quota_spent", 0),
            "created_at": t.created_at, "booking": "Travel Director never books: the traveler books via the links."}


def alternatives(db: Session, lead_id: int, days: int = 14) -> dict:
    """Same destination and cabin, any origin: compare total cost from home (history-based, no quota)."""
    lead = db.get(Lead, lead_id)
    if lead is None or not lead.destination:
        raise TripError("unknown lead or unresolved destination")
    home = places.place_code(str(get_profile(db).get("home_airport", "ATL")))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.scalars(select(Lead).where(Lead.kind == "flight", Lead.destination == lead.destination,
                                         Lead.cabin == lead.cabin, Lead.canonical_lead_id.is_(None),
                                         Lead.status != "expired", Lead.last_seen_at >= since)).all()
    out = []
    for l in rows:
        pos = None if l.origin == home else (positioning_estimate(db, home, l.origin) if l.origin else None)
        total = None
        if l.usd_amount is not None and (l.origin == home or pos):
            total = float(l.usd_amount) + (pos["price"] if pos else 0)
        out.append({"lead_id": l.id, "origin": l.origin or (l.details or {}).get("origin_city"),
                    "price": float(l.usd_amount) if l.usd_amount is not None else None,
                    "verification_level": l.verification_level,
                    "positioning": pos, "total_from_home_per_person": total, "this_lead": l.id == lead.id})
    out.sort(key=lambda r: (r["total_from_home_per_person"] is None, r["total_from_home_per_person"] or 0))
    return {"destination": lead.destination, "cabin": lead.cabin, "home": home, "options": out,
            "note": "Totals add a positioning estimate from history only; None means positioning cost unknown."}
