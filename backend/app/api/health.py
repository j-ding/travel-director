"""Health endpoints.

/health        liveness for Docker: process is up. No DB call, no detail.
/health/ready  readiness: DB, migrations at head, scheduler heartbeat. 503 if any check fails.
Neither is exposed through Tailscale Funnel (only /mcp is).
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.database.migrations import head_revision
from app.database.session import get_db
from app.models import SystemState
from app.scheduler.jobs import HEARTBEAT_KEY, scheduler_running

router = APIRouter(tags=["health"])


@router.get("/health")
def liveness() -> dict:
    return {"status": "ok"}


def readiness_checks(db: Session, settings: Settings) -> dict:
    checks: dict[str, dict] = {}
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = {"ok": True}
    except Exception as exc:  # noqa: BLE001
        checks["database"] = {"ok": False, "error": type(exc).__name__}
        return checks

    current = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
    head = head_revision()
    checks["migrations"] = {"ok": current == head, "current": current, "head": head}

    if settings.scheduler_enabled:
        hb = db.scalar(select(SystemState).where(SystemState.key == HEARTBEAT_KEY))
        age = None
        if hb is not None:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(hb.value["at"])).total_seconds()
        ok = scheduler_running() and age is not None and age < settings.heartbeat_seconds * 3
        checks["scheduler"] = {"ok": ok, "running": scheduler_running(),
                               "heartbeat_age_s": round(age, 1) if age is not None else None}
    else:
        checks["scheduler"] = {"ok": True, "running": False, "note": "disabled by SCHEDULER_ENABLED"}
    return checks


@router.get("/health/ready")
def readiness(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> JSONResponse:
    checks = readiness_checks(db, settings)
    ok = all(c["ok"] for c in checks.values())
    return JSONResponse({"status": "ok" if ok else "degraded", "checks": checks}, status_code=200 if ok else 503)
