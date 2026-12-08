"""Adapter contract: fetch() -> list[RawItemIn]; parse(RawItemIn) -> list[LeadIn].

Everything an adapter returns is untrusted third-party content: it is stored as data,
stripped of markup, truncated, and never interpreted as instructions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from sqlalchemy.orm import Session

from app.models import Source


class SourceSkipped(Exception):
    """Not an error: nothing to do (e.g. robots.txt disallows, not modified)."""


class SourceConfigError(Exception):
    """Missing settings or credentials; the source can't run until the user fixes them."""


@dataclass
class RawItemIn:
    content_hash: str
    title: str | None
    url: str | None
    excerpt: str | None
    published_at: datetime | None = None
    payload: dict = field(default_factory=dict)


@dataclass
class LeadIn:
    kind: str                          # flight / hotel / award / package
    title: str
    price: Decimal | None = None
    currency: str | None = None
    cabin: str | None = None           # economy / premium_economy / business / first
    origin_city: str | None = None
    destination_city: str | None = None
    destination_country: str | None = None
    carrier: str | None = None
    trip_type: str | None = None       # rt / ow
    url: str | None = None
    price_is_per_person: bool | None = True
    travel_window: str | None = None
    details: dict = field(default_factory=dict)


class Adapter(Protocol):
    def fetch(self, source: Source, db: Session) -> list[RawItemIn]: ...
    def parse(self, item: RawItemIn) -> list[LeadIn]: ...
