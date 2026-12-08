"""Run one source: fetch -> store raw items (dedupe by hash) -> parse new items -> upsert leads
-> record advertised prices -> update source health and daily metrics.

Cross-source dedupe, FX conversion and city->airport normalization are Phase 4.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import func, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import Redactor
from app.intelligence.normalize import normalize_lead
from app.intelligence.scoring import score_lead
from app.database.session import get_sessionmaker
from app.models import IngestionRun, Lead, PriceObservation, RawItem, Source, SourceMetricsDaily
from app.sources.base import LeadIn, SourceConfigError, SourceSkipped
from app.sources.imap_inbox import ImapAdapter
from app.sources.reddit import RedditAdapter
from app.sources.rss import RssAdapter
from app.sources.text import sha256, slug

log = logging.getLogger(__name__)
ADAPTERS = {"rss": RssAdapter, "imap": ImapAdapter, "reddit": RedditAdapter}
POLLABLE_TYPES = set(ADAPTERS)
_QUIET_SKIPS = ("not modified", "no new messages")


def lead_fingerprint(source_id: str, li: LeadIn) -> str:
    return sha256(li.kind, source_id, slug(li.origin_city), slug(li.destination_city), li.cabin,
                  str(li.price) if li.price is not None else None, li.currency, li.trip_type, slug(li.carrier),
                  None if (li.origin_city or li.destination_city) else slug(li.title))


def route_key(li: LeadIn) -> str | None:
    """Provisional city-slug key; normalize_lead() replaces it with place codes when cities resolve."""
    if li.kind == "flight" and li.origin_city and li.destination_city and li.cabin:
        return f"flight:{slug(li.origin_city)}-{slug(li.destination_city)}:{li.cabin}:{li.trip_type or 'na'}"
    return None


def _upsert_lead(db: Session, source: Source, raw_id: int, li: LeadIn) -> bool:
    details = {**li.details, "origin_city": li.origin_city, "destination_city": li.destination_city,
               "destination_country": li.destination_country, "carrier": li.carrier, "trip_type": li.trip_type}
    values = dict(
        kind=li.kind, fingerprint=lead_fingerprint(source.id, li), source_id=source.id, raw_item_id=raw_id,
        title=li.title[:1000], cabin=li.cabin, price=li.price, currency=li.currency,
        usd_amount=li.price if li.currency == "USD" else None, price_is_per_person=li.price_is_per_person,
        verification_level="advertised", url=li.url, travel_window=li.travel_window, route_key=route_key(li),
        details={k: v for k, v in details.items() if v is not None},
    )
    stmt = insert(Lead).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=["fingerprint"], set_={"last_seen_at": func.now()})
    # xmax = 0 means the row was inserted by this statement, not updated.
    lead_id, inserted = db.execute(stmt.returning(Lead.id, literal_column("(xmax = 0)"))).one()
    lead = db.get(Lead, lead_id)
    if li.price is not None and li.currency and lead.route_key:
        fxd = (lead.details or {}).get("fx") or {}
        db.add(PriceObservation(lead_id=lead_id, source_id=source.id, route_key=lead.route_key, price=li.price,
                                currency=li.currency, usd_amount=lead.usd_amount,
                                fx_rate=Decimal(fxd["rate"]) if fxd and lead.usd_amount is not None else None,
                                fx_date=date.fromisoformat(fxd["date"]) if fxd and lead.usd_amount is not None else None,
                                verification_level="advertised", details={"origin": "ingest"}))
    if inserted:
        db.flush()
        normalize_lead(db, lead)     # resolve places, unify keys, FX, link duplicates
        db.flush()
        score_lead(db, lead)
    return bool(inserted)


def _record_metrics(db: Session, source_id: str, items: int, leads: int, errors: int) -> None:
    stmt = insert(SourceMetricsDaily).values(source_id=source_id, day=datetime.now(timezone.utc).date(),
                                             items=items, leads=leads, errors=errors)
    t, ex = SourceMetricsDaily.__table__.c, stmt.excluded   # bracket access: `items` shadows a method
    db.execute(stmt.on_conflict_do_update(
        index_elements=["source_id", "day"],
        set_={k: t[k] + ex[k] for k in ("items", "leads", "errors")}))


def _reliability(db: Session, source_id: str) -> float | None:
    statuses = db.scalars(select(IngestionRun.status).where(IngestionRun.source_id == source_id,
                                                            IngestionRun.status.in_(("ok", "error")))
                          .order_by(IngestionRun.started_at.desc()).limit(20)).all()
    return round(100 * statuses.count("ok") / len(statuses), 2) if statuses else None


def run_source(source_id: str, force: bool = False) -> dict:
    redact = Redactor(get_settings().secret_values())
    with get_sessionmaker()() as db:
        source = db.get(Source, source_id)
        if source is None:
            return {"source": source_id, "status": "error", "error": "unknown source"}
        if not source.enabled and not force:
            return {"source": source_id, "status": "skipped", "error": "source disabled"}
        adapter_cls = ADAPTERS.get(source.type)
        if adapter_cls is None:
            return {"source": source_id, "status": "skipped",
                    "error": f"type '{source.type}' is not polled (providers are used on demand)"}
        run = IngestionRun(source_id=source_id)
        db.add(run)
        db.commit()

        now = datetime.now(timezone.utc)
        new_items = new_leads = item_errors = 0
        try:
            adapter = adapter_cls(source)
            items = adapter.fetch(source, db)
            run.items_fetched = len(items)
            for item in items:
                try:
                    with db.begin_nested():
                        stored = {k: v for k, v in item.payload.items() if not k.startswith("_")}
                        stmt = insert(RawItem).values(
                            source_id=source_id, ingestion_run_id=run.id, url=item.url, title=item.title,
                            excerpt=item.excerpt, content_hash=item.content_hash, published_at=item.published_at,
                            payload=stored,
                        ).on_conflict_do_nothing(constraint="uq_raw_item_source_hash").returning(RawItem.id)
                        raw_id = db.execute(stmt).scalar_one_or_none()
                        if raw_id is None:
                            continue  # seen before
                        new_items += 1
                        for li in adapter.parse(item):
                            new_leads += _upsert_lead(db, source, raw_id, li)
                except Exception as exc:  # noqa: BLE001 - one bad item must not sink the run
                    item_errors += 1
                    log.warning(redact(f"{source_id}: item failed: {type(exc).__name__}: {exc}"))
            run.status = "ok"
            source.last_success_at, source.last_error = now, None
        except SourceSkipped as exc:
            run.status, run.error = "skipped", str(exc)
            if str(exc) in _QUIET_SKIPS:
                source.last_success_at = now
            else:
                source.last_error_at, source.last_error = now, str(exc)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            msg = redact(f"{type(exc).__name__}: {exc}")[:1000]
            if isinstance(exc, SourceConfigError):
                msg = "configuration: " + msg
            run = db.merge(run)
            source = db.get(Source, source_id)
            run.status, run.error = "error", msg
            source.last_error_at, source.last_error = now, msg
            log.warning(f"source {source_id} failed: {msg}")
        run.finished_at = datetime.now(timezone.utc)
        run.leads_created = new_leads
        _record_metrics(db, source_id, new_items, new_leads, 1 if run.status == "error" else item_errors)
        db.flush()
        source.reliability_score = _reliability(db, source_id)
        db.commit()
        summary = {"source": source_id, "status": run.status, "items_fetched": run.items_fetched,
                   "new_items": new_items, "new_leads": new_leads, "item_errors": item_errors, "error": run.error}
        log.info(f"ingest {summary}")
        return summary
