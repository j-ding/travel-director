"""Traveler profile: defaults from the skill's references/traveler-profile.md, overridden by the DB row."""
from __future__ import annotations

import copy

from sqlalchemy.orm import Session

from app.models import AuditLog, TravelerProfile

DEFAULT_PROFILE: dict = {
    "home_airport": "ATL",
    "alternate_origins_ok": True,
    "destinations": "worldwide",
    "budget": "flexible",
    "interests": {"cabins": ["economy", "premium_economy", "business", "first"],
                  "stays": ["five_star", "luxury_resort", "villa", "unique", "overwater", "safari_lodge", "ski",
                            "beachfront"]},
    "trip_types": ["planned", "spontaneous"],
    "spontaneous": {"earliest_departure": "tomorrow", "duration_days": [7, 14]},
    "travelers": "unknown",
    "pricing": ["cash", "award"],
    "points_balances": {},
    "avoid": [],
    "passport_valid_until": "unknown",
}
FORBIDDEN = ("card", "cvv", "cvc", "passport_number", "password", "pin", "ssn", "account_number")


def _check(obj, path="") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if any(f in str(k).lower() for f in FORBIDDEN):
                raise ValueError(f"'{path}{k}' looks like sensitive data; it is never stored")
            _check(v, f"{path}{k}.")


def get_profile(db: Session) -> dict:
    row = db.get(TravelerProfile, 1)
    merged = copy.deepcopy(DEFAULT_PROFILE)
    if row:
        merged.update(row.data)
    return merged


def update_profile(db: Session, changes: dict, actor: str) -> dict:
    _check(changes)
    row = db.get(TravelerProfile, 1)
    if row is None:
        row = TravelerProfile(id=1, data={})
        db.add(row)
    before = dict(row.data)
    row.data = {**row.data, **changes}
    db.add(AuditLog(actor=actor, action="profile_updated", entity="traveler_profile", entity_id="1",
                    details={"changed": sorted(changes), "before": {k: before.get(k) for k in changes}}))
    db.commit()
    return get_profile(db)
