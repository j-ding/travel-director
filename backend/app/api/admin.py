"""Admin API: LAN/tailnet only (never Funneled) and token-protected on top of that."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.security import require_admin_token
from app.api.health import readiness_checks
from app.database.session import get_db
from app.models import AuditLog, IngestionRun, Lead, PriceObservation, Source, SystemState
from app.scheduler.jobs import scheduled_jobs, sync_source_jobs
from app.sources.ingest import run_source
from app.sources.registry import load_registry, sync_registry

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_token)])


@router.get("/status")
def status(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict:
    state = {s.key: s.value for s in db.scalars(select(SystemState))}
    return {
        "checks": readiness_checks(db, settings),
        "jobs": scheduled_jobs(),
        "counts": {
            "sources_enabled": db.scalar(select(func.count()).select_from(Source).where(Source.enabled)),
            "sources_total": db.scalar(select(func.count()).select_from(Source)),
            "leads": db.scalar(select(func.count()).select_from(Lead)),
            "price_observations": db.scalar(select(func.count()).select_from(PriceObservation)),
            "ingestion_runs": db.scalar(select(func.count()).select_from(IngestionRun)),
        },
        "last_backup": state.get("last_backup"),
        "providers": {
            "serpapi": bool(settings.serpapi_api_key and settings.serpapi_api_key.get_secret_value()),
            "duffel": bool(settings.duffel_api_key and settings.duffel_api_key.get_secret_value()),
            "seats_aero": bool(settings.seats_aero_api_key and settings.seats_aero_api_key.get_secret_value()),
        },
    }


@router.get("/sources")
def list_sources(db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(select(Source).order_by(Source.category, Source.id))
    return [{"id": s.id, "name": s.name, "category": s.category, "type": s.type, "enabled": s.enabled,
             "status": s.status, "in_registry": s.in_registry, "poll_minutes": s.poll_minutes,
             "missing_credentials": s.config.get("missing_credentials", False),
             "last_success_at": s.last_success_at, "last_error_at": s.last_error_at,
             "last_error": s.last_error} for s in rows]


@router.post("/sources/reload")
def reload_sources(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> dict:
    counts = sync_registry(db, load_registry(settings.sources_file))
    db.add(AuditLog(actor="admin", action="sources_reloaded", details=counts))
    db.commit()
    return {**counts, "jobs": sync_source_jobs()}


@router.post("/sources/{source_id}/poll")
def poll_now(source_id: str, force: bool = False) -> dict:
    """Run one source now. force=true runs it even if disabled (e.g. to test a feed from the NAS)."""
    return run_source(source_id, force=force)


@router.get("/sources/{source_id}/runs")
def source_runs(source_id: str, limit: int = 20, db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(select(IngestionRun).where(IngestionRun.source_id == source_id)
                      .order_by(IngestionRun.started_at.desc()).limit(min(max(limit, 1), 200)))
    return [{"started_at": r.started_at, "finished_at": r.finished_at, "status": r.status,
             "items_fetched": r.items_fetched, "leads_created": r.leads_created, "error": r.error} for r in rows]



@router.get("/audit")
def audit(limit: int = 50, db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(select(AuditLog).order_by(AuditLog.at.desc()).limit(min(max(limit, 1), 500)))
    return [{"at": a.at, "actor": a.actor, "action": a.action, "entity": a.entity,
             "entity_id": a.entity_id, "details": a.details} for a in rows]
