"""Scheduled upkeep: airport data load, FX refresh, normalization backfill, expiry, rescoring."""
from __future__ import annotations

import csv
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.database.session import get_sessionmaker
from app.intelligence import fx, places
from app.intelligence.normalize import normalize_lead
from app.intelligence.scoring import score_lead
from app.models import Airport, Lead, SystemState

log = logging.getLogger(__name__)
EXPIRE_AFTER_DAYS = 14
RESCORE_WINDOW_DAYS = 14


def load_airports(db: Session) -> dict:
    version = places.data_version()
    row = db.get(SystemState, "airport_data_version")
    if row and row.value.get("version") == version:
        return {"loaded": False, "version": version}
    with open(places.DATA / "airports.csv", encoding="utf-8", newline="") as f:
        rows = [{"iata": r["iata"], "name": r["name"], "city": r["city"] or None, "country": r["country"] or None,
                 "latitude": r["lat"], "longitude": r["lon"], "type": r["type"],
                 "place_code": places.place_code(r["iata"])} for r in csv.DictReader(f)]
    db.execute(delete(Airport))
    for i in range(0, len(rows), 1000):
        db.execute(insert(Airport), rows[i:i + 1000])
    stmt = insert(SystemState).values(key="airport_data_version", value={"version": version, "rows": len(rows)})
    db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": stmt.excluded.value}))
    db.commit()
    return {"loaded": True, "version": version, "rows": len(rows)}


def refresh_fx_and_convert() -> dict:
    with get_sessionmaker()() as db:
        out = fx.refresh_rates(db)
        since = datetime.now(timezone.utc) - timedelta(days=30)
        pending = db.scalars(select(Lead).where(Lead.currency != "USD", Lead.usd_amount.is_(None),
                                                Lead.last_seen_at >= since)).all()
        for lead in pending:
            normalize_lead(db, lead)
            db.flush()
            score_lead(db, lead)
        db.commit()
        out["converted"] = len(pending)
        log.info(f"fx refresh: {out}")
        return out


def daily_maintenance() -> dict:
    now = datetime.now(timezone.utc)
    with get_sessionmaker()() as db:
        expired = db.execute(update(Lead).where(Lead.status.in_(("new", "live")),
                                                Lead.last_seen_at < now - timedelta(days=EXPIRE_AFTER_DAYS))
                             .values(status="expired")).rowcount
        backfill = db.scalars(select(Lead).where(Lead.normalized_at.is_(None)).limit(5000)).all()
        for lead in backfill:
            normalize_lead(db, lead)
        db.flush()
        rescored = 0
        active = db.scalars(select(Lead).where(Lead.status != "expired", Lead.canonical_lead_id.is_(None),
                                               Lead.last_seen_at >= now - timedelta(days=RESCORE_WINDOW_DAYS))).all()
        for lead in active:
            rescored += score_lead(db, lead, only_if_changed=True) is not None
        db.commit()
        out = {"expired": expired, "normalized": len(backfill), "rescored": rescored}
        log.info(f"maintenance: {out}")
        return out
