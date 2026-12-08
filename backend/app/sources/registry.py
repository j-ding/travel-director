"""Load config/sources.yaml and sync it into the `source` table.

The YAML owns static fields (name, type, url, enabled, ...). Runtime fields
(last_success_at, last_error, reliability_score) live only in the database.
A source whose `auth: env:VAR` is unset is treated as disabled: needs credentials.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, Source

log = logging.getLogger(__name__)


class SourceSpec(BaseModel):
    model_config = {"extra": "allow"}

    name: str
    category: Literal["flights", "hotels", "award_travel", "packages", "community", "news", "inbox"]
    type: Literal["rss", "api", "imap", "reddit", "web"]
    url: str | None = None
    enabled: bool = False
    priority: Literal["low", "normal", "high"] = "normal"
    poll_minutes: int | None = Field(default=None, ge=15)   # nobody gets polled faster than 15 min
    auth: str = "none"
    status: Literal["verified", "likely", "manual_only", "paid", "closed"] = "likely"
    coverage: dict = Field(default_factory=dict)
    restrictions: str | None = None

    @field_validator("auth")
    @classmethod
    def _auth_format(cls, v: str) -> str:
        if v != "none" and not v.startswith("env:"):
            raise ValueError("auth must be 'none' or 'env:VARIABLE_NAME' (never a literal secret)")
        return v

    def missing_credentials(self) -> bool:
        return self.auth.startswith("env:") and not os.environ.get(self.auth[4:], "").strip()

    def effective_enabled(self) -> bool:
        return self.enabled and self.status not in ("manual_only", "closed") and not self.missing_credentials()


def load_registry(path: str | Path) -> dict[str, SourceSpec]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    sources = raw.get("sources") or {}
    if not isinstance(sources, dict):
        raise ValueError("sources.yaml: 'sources' must be a mapping of id -> spec")
    out: dict[str, SourceSpec] = {}
    for key, spec in sources.items():
        if not isinstance(key, str) or not key.replace("_", "").isalnum() or len(key) > 64:
            raise ValueError(f"sources.yaml: bad source id {key!r} (use snake_case, max 64 chars)")
        out[key] = SourceSpec.model_validate(spec)
    return out


def sync_registry(db: Session, specs: dict[str, SourceSpec]) -> dict[str, int]:
    """Upsert registry rows; sources removed from YAML are disabled, never deleted (history stays)."""
    existing = {s.id: s for s in db.scalars(select(Source))}
    counts = {"added": 0, "updated": 0, "retired": 0}
    for key, spec in specs.items():
        enabled = spec.effective_enabled()
        extra = spec.model_extra or {}
        config = {"auth": spec.auth, "coverage": spec.coverage, "restrictions": spec.restrictions,
                  "requested_enabled": spec.enabled, "missing_credentials": spec.missing_credentials(), **extra}
        row = existing.get(key)
        if row is None:
            db.add(Source(id=key, name=spec.name, category=spec.category, type=spec.type, url=spec.url,
                          enabled=enabled, priority=spec.priority, poll_minutes=spec.poll_minutes,
                          status=spec.status, config=config, in_registry=True))
            db.add(AuditLog(actor="system", action="source_added", entity="source", entity_id=key,
                            details={"enabled": enabled}))
            counts["added"] += 1
            continue
        if row.enabled != enabled:
            db.add(AuditLog(actor="system", action="source_enabled" if enabled else "source_disabled",
                            entity="source", entity_id=key,
                            details={"reason": "sources.yaml" if not spec.missing_credentials() else "missing credentials"}))
        row.name, row.category, row.type, row.url = spec.name, spec.category, spec.type, spec.url
        row.enabled, row.priority, row.poll_minutes = enabled, spec.priority, spec.poll_minutes
        row.status, row.config, row.in_registry = spec.status, config, True
        counts["updated"] += 1
    for key, row in existing.items():
        if key not in specs and row.in_registry:
            row.in_registry, row.enabled = False, False
            db.add(AuditLog(actor="system", action="source_retired", entity="source", entity_id=key))
            counts["retired"] += 1
    db.commit()
    return counts
