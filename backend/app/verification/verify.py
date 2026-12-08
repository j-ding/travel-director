"""Verify a flight lead with one SerpApi Google Flights search on dates the caller chooses.

Feeds rarely state exact dates, so dates are an input (from the user, or from Claude after reading
the deal page). Never auto-probes arbitrary dates: a miss on made-up dates proves nothing and burns quota.
Outcome levels: found within tolerance -> lead becomes `search_result`; otherwise "not found on re-check".
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.intelligence.scoring import score_lead
from app.models import AuditLog, Lead, Verification
from app.providers import serpapi

MATCH_TOLERANCE = Decimal("1.10")   # re-check price within +10% of advertised counts as found


class NotVerifiable(Exception):
    pass


def verify_flight_lead(db: Session, lead_id: int, outbound_date: date, return_date: date | None) -> dict:
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise NotVerifiable("unknown lead")
    if lead.canonical_lead_id:
        raise NotVerifiable(f"lead duplicates #{lead.canonical_lead_id}; verify that one")
    if lead.kind != "flight":
        raise NotVerifiable("only flight leads can be verified automatically (hotel leads lack a property)")
    if not (lead.origin and lead.destination):
        raise NotVerifiable("origin/destination not resolved to airports; see details.resolution")
    trip = (lead.details or {}).get("trip_type")
    if trip == "rt" and return_date is None:
        raise NotVerifiable("this is a roundtrip fare: return_date is required")
    if trip == "ow" and return_date is not None:
        raise NotVerifiable("this is a one-way fare: omit return_date")

    result = serpapi.search_flights(db, lead.origin, lead.destination, outbound_date, return_date,
                                    lead.cabin or "economy", adults=1, currency="USD", lead_id=lead.id)
    best = result["options"][0]["price"] if result["options"] else None
    advertised = lead.usd_amount
    found = best is not None and advertised is not None and Decimal(str(best)) <= advertised * MATCH_TOLERANCE
    if best is None:
        note = "no itineraries returned for these dates"
    elif advertised is None:
        note = f"lowest {best} USD; advertised price unknown in USD"
    else:
        note = f"lowest {best} USD vs advertised {advertised} USD ({float(Decimal(str(best)) / advertised):.0%})"
    v = Verification(lead_id=lead.id, level="search_result", checked_via="google_flights (SerpApi)", found=found,
                     price_total=Decimal(str(best)) if best is not None else None, currency="USD",
                     includes_taxes=True, quota_spent=1,
                     notes=("FOUND: " if found else "NOT FOUND on re-check: ") + note,
                     raw={"outbound_date": outbound_date.isoformat(),
                          "return_date": return_date.isoformat() if return_date else None,
                          "options": result["options"][:3], "google_flights_url": result.get("google_flights_url")})
    db.add(v)
    if found:
        lead.verification_level = "search_result"
        lead.status = "live"
    db.add(AuditLog(actor="admin", action="lead_verified", entity="lead", entity_id=str(lead.id),
                    details={"found": found, "best": best}))
    db.flush()
    score = score_lead(db, lead)
    db.commit()
    return {"lead_id": lead.id, "found": found, "notes": v.notes, "checked_at": v.checked_at.isoformat(),
            "verification_level": lead.verification_level, "options": result["options"][:5],
            "google_flights_url": result.get("google_flights_url"), "quota": result["quota"],
            "score": None if score is None else {"deal": float(score.deal), "opportunity": float(score.opportunity),
                                                 "drop_everything": float(score.drop_everything),
                                                 "priority": score.priority, "notes": score.notes}}
