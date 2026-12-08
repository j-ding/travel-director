from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import admin, health, intel, mcp_placeholder, providers, trips
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.database.session import get_sessionmaker
from app.intelligence.maintenance import load_airports, refresh_fx_and_convert
from app.scheduler.jobs import start_scheduler, stop_scheduler, sync_source_jobs
from app.sources.registry import load_registry, sync_registry

log = logging.getLogger("travel_director")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level, settings.secret_values())
    try:
        with get_sessionmaker()() as db:
            counts = sync_registry(db, load_registry(settings.sources_file))
        log.info(f"source registry synced: {counts}")
    except FileNotFoundError:
        log.warning(f"no source registry at {settings.sources_file}; continuing without sources")
    with get_sessionmaker()() as db:
        log.info(f"airport data: {load_airports(db)}")
    if settings.poll_jobs_enabled:
        try:
            log.info(f"fx at startup: {refresh_fx_and_convert()}")
        except Exception as exc:  # noqa: BLE001 - FX outage must not block startup
            log.warning(f"fx refresh failed at startup: {type(exc).__name__}: {exc}")
    if settings.scheduler_enabled:
        start_scheduler()
        log.info(f"poll jobs: {sync_source_jobs()}")
    log.info("travel-director api started")
    yield
    stop_scheduler()
    log.info("travel-director api stopped")


app = FastAPI(title="Travel Director", version="0.5.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # no public schema browsing
app.include_router(health.router)
app.include_router(admin.router)
app.include_router(providers.router)
app.include_router(intel.router)
app.include_router(trips.router)
app.include_router(mcp_placeholder.router)
