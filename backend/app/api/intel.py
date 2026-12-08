"""Leads, scores, history, verification and profile (admin only; Phase 6 exposes these over MCP)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.security import require_admin_token
from app.database.session import get_db
from app.intelligence import maintenance
from app.intelligence.history import route_history
from app.intelligence.profile import get_profile, update_profile
from app.intelligence.scoring import freshness
from app.models import Lead, Score, SystemState, Verification
from app.providers import serpapi
from app.verification.verify import NotVerifiable, verify_flight_lead

router = APIRouter(prefix="/admin", tags=["intelligence"], dependencies=[Depends(require_admin_token)])


def _latest_scores(db: Session, ids: list[int]) -> dict[int, Score]:
    if not ids:
        return {}
    sub = (select(Score.lead_id, func.max(Score.scored_at).label("m")).where(Score.lead_id.in_(ids))
           .group_by(Score.lead_id).subquery())
    rows = db.scalars(select(Score).join(sub, (Score.lead_id == sub.c.lead_id) & (Score.scored_at == sub.c.m)))
    return {s.lead_id: s for s in rows}


def _dupe_sources(db: Session, ids: list[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    if ids:
        for cid, sid in db.execute(select(Lead.canonical_lead_id, Lead.source_id).where(Lead.canonical_lead_id.in_(ids))):
            out.setdefault(cid, []).append(sid)
    return out


def _score_dict(s: Score | None) -> dict | None:
    return None if s is None else {"deal": float(s.deal), "opportunity": float(s.opportunity),
                                   "drop_everything": float(s.drop_everything), "priority": s.priority,
                                   "scored_at": s.scored_at}


def _lead_dict(l: Lead, s: Score | None, dupes: list[str]) -> dict:
    return {"id": l.id, "kind": l.kind, "title": l.title, "route_key": l.route_key, "origin": l.origin,
            "destination": l.destination, "cabin": l.cabin, "price": l.price, "currency": l.currency,
            "usd_amount": l.usd_amount, "verification_level": l.verification_level, "status": l.status,
            "source_id": l.source_id, "also_seen_in": dupes, "url": l.url, "first_seen_at": l.first_seen_at,
            "last_seen_at": l.last_seen_at, "cents_per_mile": (l.details or {}).get("cents_per_mile"),
            "score": _score_dict(s)}


@router.get("/leads")
def leads(limit: int = 50, kind: str | None = None, source_id: str | None = None,
          sort: Literal["recent", "score"] = "recent", include_duplicates: bool = False,
          include_expired: bool = False, db: Session = Depends(get_db)) -> list[dict]:
    """Leads with latest scores. Prices are ADVERTISED unless verification_level says otherwise."""
    q = select(Lead)
    if not include_duplicates:
        q = q.where(Lead.canonical_lead_id.is_(None))
    if not include_expired:
        q = q.where(Lead.status != "expired")
    if kind:
        q = q.where(Lead.kind == kind)
    if source_id:
        q = q.where(Lead.source_id == source_id)
    limit = min(max(limit, 1), 500)
    if sort == "score":
        latest = (select(Score.lead_id, func.max(Score.drop_everything).label("de")).group_by(Score.lead_id).subquery())
        q = q.join(latest, latest.c.lead_id == Lead.id).order_by(latest.c.de.desc(), Lead.last_seen_at.desc())
    else:
        q = q.order_by(Lead.last_seen_at.desc(), Lead.id.desc())
    rows = db.scalars(q.limit(limit)).all()
    ids = [l.id for l in rows]
    scores, dupes = _latest_scores(db, ids), _dupe_sources(db, ids)
    return [_lead_dict(l, scores.get(l.id), dupes.get(l.id, [])) for l in rows]


@router.get("/leads/worth-verifying")
def worth_verifying(limit: int = 10, days: int = 3, db: Session = Depends(get_db)) -> list[dict]:
    """Where to spend SerpApi quota: recent, unverified, resolvable flight leads ranked by score."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.scalars(select(Lead).where(Lead.kind == "flight", Lead.canonical_lead_id.is_(None),
                                         Lead.status != "expired", Lead.verification_level == "advertised",
                                         Lead.origin.is_not(None), Lead.destination.is_not(None),
                                         Lead.last_seen_at >= since)).all()
    scores = _latest_scores(db, [l.id for l in rows])
    def rank(l: Lead):   # score first; then cheaper per mile (useful while history is still thin)
        cpm = (l.details or {}).get("cents_per_mile")
        return (-float(scores[l.id].drop_everything), cpm if cpm is not None else 1e9)
    ranked = sorted((l for l in rows if l.id in scores), key=rank)[: min(max(limit, 1), 50)]
    dupes = _dupe_sources(db, [l.id for l in ranked])
    return [{**_lead_dict(l, scores[l.id], dupes.get(l.id, [])),
             "needs": "travel dates (feeds rarely state them): POST /admin/leads/{id}/verify"} for l in ranked]


@router.get("/leads/{lead_id}")
def lead_detail(lead_id: int, db: Session = Depends(get_db)) -> dict:
    l = db.get(Lead, lead_id)
    if l is None:
        raise HTTPException(404, "unknown lead")
    scores = db.scalars(select(Score).where(Score.lead_id == lead_id).order_by(Score.scored_at.desc()).limit(10)).all()
    verifs = db.scalars(select(Verification).where(Verification.lead_id == lead_id)
                        .order_by(Verification.checked_at.desc()).limit(10)).all()
    dupes = db.scalars(select(Lead).where(Lead.canonical_lead_id == lead_id)).all()
    return {
        **_lead_dict(l, scores[0] if scores else None, [d.source_id for d in dupes]),
        "details": l.details, "canonical_lead_id": l.canonical_lead_id, "freshness": freshness(db, l),
        "score_inputs": scores[0].inputs if scores else None, "score_notes": scores[0].notes if scores else None,
        "score_history": [_score_dict(s) for s in scores],
        "verifications": [{"checked_at": v.checked_at, "found": v.found, "level": v.level, "price_total": v.price_total,
                           "currency": v.currency, "checked_via": v.checked_via, "notes": v.notes} for v in verifs],
        "duplicates": [{"id": d.id, "source_id": d.source_id, "price": d.price, "currency": d.currency,
                        "title": d.title} for d in dupes],
        "history": route_history(db, l.route_key, {l.id} | {d.id for d in dupes}) if l.route_key else None,
    }


class VerifyRequest(BaseModel):
    outbound_date: date
    return_date: date | None = None

    @model_validator(mode="after")
    def _dates(self):
        if self.outbound_date < date.today():
            raise ValueError("outbound_date is in the past")
        if self.return_date and self.return_date < self.outbound_date:
            raise ValueError("return_date is before outbound_date")
        return self


@router.post("/leads/{lead_id}/verify")
def verify(lead_id: int, req: VerifyRequest, db: Session = Depends(get_db)) -> dict:
    """Spends 1 SerpApi search."""
    try:
        return verify_flight_lead(db, lead_id, req.outbound_date, req.return_date)
    except NotVerifiable as exc:
        raise HTTPException(422, str(exc))
    except serpapi.ProviderNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except serpapi.QuotaExceeded as exc:
        raise HTTPException(429, str(exc))
    except serpapi.ProviderError as exc:
        raise HTTPException(502, str(exc))


@router.get("/history")
def history(route_key: str, db: Session = Depends(get_db)) -> dict:
    return route_history(db, route_key)


@router.get("/profile")
def profile(db: Session = Depends(get_db)) -> dict:
    return get_profile(db)


@router.patch("/profile")
def patch_profile(changes: dict = Body(...), db: Session = Depends(get_db)) -> dict:
    try:
        return update_profile(db, changes, actor="admin")
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@router.get("/fx")
def fx_status(db: Session = Depends(get_db)) -> dict:
    row = db.get(SystemState, "fx:ecb")
    return {"date": row.value.get("date"), "fetched_at": row.value.get("fetched_at"),
            "currencies": len(row.value.get("rates", {}))} if row else {"date": None}


@router.post("/maintenance/run")
def run_maintenance(fx: bool = True) -> dict:
    out: dict = {}
    if fx:
        try:
            out["fx"] = maintenance.refresh_fx_and_convert()
        except Exception as exc:  # noqa: BLE001
            out["fx"] = {"error": type(exc).__name__}
    out["maintenance"] = maintenance.daily_maintenance()
    return out
