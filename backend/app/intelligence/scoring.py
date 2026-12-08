"""Score leads with the skill's score_deal.py rubric, using only inputs we actually have.

Unknown inputs are left out (the script treats them as neutral or withholds points) and listed in
`inputs.unknown`, so a score never looks better-informed than it is.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.intelligence import places
from app.intelligence.history import route_history
from app.intelligence.profile import get_profile
from app.intelligence.score_deal import score as score_opportunity
from app.models import Lead, Score, Verification

FRESHNESS = {"flight": timedelta(hours=6), "hotel": timedelta(hours=24)}
CABIN_EXPERIENCE = {"economy": 4, "premium_economy": 6, "business": 8, "first": 10}


def latest_verification(db: Session, lead_id: int) -> Verification | None:
    return db.scalar(select(Verification).where(Verification.lead_id == lead_id)
                     .order_by(Verification.checked_at.desc()).limit(1))


def freshness(db: Session, lead: Lead) -> dict:
    v = latest_verification(db, lead.id)
    if v is None:
        return {"verified_at": None, "age_hours": None, "stale": None}
    age = datetime.now(timezone.utc) - v.checked_at
    limit = FRESHNESS.get(lead.kind, timedelta(hours=24))
    return {"verified_at": v.checked_at.isoformat(), "age_hours": round(age.total_seconds() / 3600, 1),
            "stale": age > limit, "found": v.found}


def build_input(db: Session, lead: Lead) -> dict:
    d = lead.details or {}
    unknown = ["destination_appeal", "season_weather", "duration_fit", "availability", "entry_requirements"]
    o: dict = {"price": float(lead.usd_amount), "verification_level": lead.verification_level,
               "availability": "unknown", "urgency": 80 if d.get("claimed_error_fare") else 50}
    dupes = {lead.id} | set(db.scalars(select(Lead.id).where(Lead.canonical_lead_id == lead.id)))
    if lead.route_key:
        h = route_history(db, lead.route_key, exclude_lead_ids=dupes)
        o["history"] = {k: h[k] for k in ("median_90d", "median_365d", "seasonal_baseline", "median_30d") if h[k]}
        g = h["google_typical_estimate"]
        if g:
            o["comparable_price"] = g["midpoint"]
            o["comparable_source"] = f"Google Flights typical price range midpoint (estimate), seen {g['observed_at'][:10]}"
    if lead.kind == "flight":
        o["tier"] = lead.cabin or "economy"
    o["terms"] = "nonrefundable" if d.get("basic_economy_only") else "unknown"
    if d.get("includes_taxes") is False:
        o["mandatory_costs_missing"] = True
    fresh = freshness(db, lead)
    if fresh["stale"]:
        o["verification_stale"] = True

    opp: dict = {}
    if lead.kind == "flight" and lead.cabin in CABIN_EXPERIENCE:
        opp["experience_quality"] = CABIN_EXPERIENCE[lead.cabin]
    profile = get_profile(db)
    home = places.place_code(str(profile.get("home_airport", "ATL")))
    if lead.kind == "flight" and (lead.origin or d.get("origin_city")):
        at_home = lead.origin == home                                 # unresolved origin: not known to be home
        opp["preference_fit"] = 8 if at_home else 4                   # non-home origin needs positioning
        opp["logistics"] = 7 if at_home else 4
    if d.get("trip_type") == "ow":
        opp["logistics"] = min(opp.get("logistics", 5), 4)          # return leg still unpriced
    o["opportunity"] = opp
    o["_unknown"] = unknown + [k for k in ("destination_appeal", "trip_cost_value") if k not in opp]
    o["_derived"] = {"home_place": home, "duplicates": sorted(dupes - {lead.id})}
    return o


def score_lead(db: Session, lead: Lead, only_if_changed: bool = False) -> Score | None:
    if lead.usd_amount is None or lead.canonical_lead_id is not None:
        return None   # no USD price yet (FX missing) or a duplicate: the canonical lead carries the score
    inp = build_input(db, lead)
    result = score_opportunity({k: v for k, v in inp.items() if not k.startswith("_")})
    if only_if_changed:
        prev = db.scalar(select(Score).where(Score.lead_id == lead.id).order_by(Score.scored_at.desc()).limit(1))
        if prev and float(prev.drop_everything) == result["drop_everything_score"] \
                and float(prev.deal) == result["deal_score"] and float(prev.opportunity) == result["opportunity_score"]:
            return None
    s = Score(lead_id=lead.id, deal=Decimal(str(result["deal_score"])),
              opportunity=Decimal(str(result["opportunity_score"])),
              drop_everything=Decimal(str(result["drop_everything_score"])), priority=result["priority"],
              inputs={k.lstrip("_"): v for k, v in inp.items()}, notes=result["notes"])
    db.add(s)
    return s
