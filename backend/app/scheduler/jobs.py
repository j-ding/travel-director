"""In-process APScheduler with a Postgres job store (jobs survive restarts).

Jobs: a heartbeat, plus one `poll:<source_id>` job per enabled pollable source (rss/imap/reddit).
Run uvicorn with a single worker, or jobs would fire once per worker.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.dialects.postgresql import insert

from app.core.config import get_settings
from app.database.session import get_engine, get_sessionmaker
from app.models import SystemState

log = logging.getLogger(__name__)
HEARTBEAT_KEY = "scheduler_heartbeat"
_scheduler: BackgroundScheduler | None = None


def heartbeat() -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_sessionmaker()() as db:
        stmt = insert(SystemState).values(key=HEARTBEAT_KEY, value={"at": now})
        db.execute(stmt.on_conflict_do_update(index_elements=["key"],
                                              set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at}))
        db.commit()


def fx_job() -> None:
    from app.intelligence.maintenance import refresh_fx_and_convert
    if get_settings().poll_jobs_enabled:        # outbound network jobs share this switch
        refresh_fx_and_convert()


def maintenance_job() -> None:
    from app.intelligence.maintenance import daily_maintenance
    daily_maintenance()


def poll_source(source_id: str) -> None:
    """Module-level so the Postgres job store can reference it by name."""
    from app.sources.ingest import run_source
    run_source(source_id)


def sync_source_jobs() -> dict:
    """Make poll jobs match the enabled sources. Safe to call repeatedly."""
    from sqlalchemy import select as _select

    from app.models import Source
    from app.sources.ingest import POLLABLE_TYPES
    if _scheduler is None:
        return {"scheduled": [], "removed": []}
    wanted: dict[str, int] = {}
    if get_settings().poll_jobs_enabled:
        with get_sessionmaker()() as db:
            wanted = {s.id: s.poll_minutes for s in db.scalars(_select(Source).where(Source.enabled))
                      if s.type in POLLABLE_TYPES and s.poll_minutes}
    existing = {j.id: j for j in _scheduler.get_jobs() if j.id.startswith("poll:")}
    removed = [jid for jid in existing if jid[5:] not in wanted]
    for jid in removed:
        _scheduler.remove_job(jid)
    for sid, minutes in wanted.items():
        job = existing.get(f"poll:{sid}")
        if job is not None and getattr(job.trigger, "interval", None) == timedelta(minutes=minutes):
            continue  # unchanged: keep its schedule
        _scheduler.add_job(poll_source, "interval", minutes=minutes, args=[sid], id=f"poll:{sid}",
                           replace_existing=True, jitter=60,
                           next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30))
    return {"scheduled": sorted(wanted), "removed": removed}


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    s = get_settings()
    sched = BackgroundScheduler(
        jobstores={"default": SQLAlchemyJobStore(engine=get_engine(), tablename="apscheduler_jobs")},
        executors={"default": ThreadPoolExecutor(4)},
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
        timezone=s.timezone,
    )
    sched.add_job(heartbeat, "interval", seconds=s.heartbeat_seconds, id="heartbeat",
                  replace_existing=True, next_run_time=datetime.now(timezone.utc))
    # ECB publishes around 16:00 CET; fetch shortly after, on weekdays.
    sched.add_job(fx_job, "cron", day_of_week="mon-fri", hour=15, minute=30, timezone="UTC", id="fx_refresh",
                  replace_existing=True)
    sched.add_job(maintenance_job, "cron", hour=4, minute=30, id="maintenance", replace_existing=True)
    sched.start()
    _scheduler = sched
    log.info("scheduler started")
    return sched


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None


def scheduler_running() -> bool:
    return _scheduler is not None and _scheduler.running


def scheduled_jobs() -> list[dict]:
    if _scheduler is None:
        return []
    return [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
            for j in _scheduler.get_jobs()]
