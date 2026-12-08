"""Travel Director schema (Phase 2). See the skill's references/architecture.md § Database tables.

Conventions: money NUMERIC(12,2) + ISO-4217 currency; timestamps timestamptz (UTC);
verification levels match references/verification.md.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Date, ForeignKey, Index, Integer,
                        Numeric, SmallInteger, String, Text, UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, created_at, updated_at

VERIFICATION_LEVELS = ("unverified", "advertised", "search_result", "live_checkout", "confirmed_bookable")
LEAD_KINDS = ("flight", "hotel", "award", "package")
_levels_sql = ", ".join(f"'{v}'" for v in VERIFICATION_LEVELS)
_kinds_sql = ", ".join(f"'{v}'" for v in LEAD_KINDS)


def _level_check(col: str = "verification_level") -> CheckConstraint:
    return CheckConstraint(f"{col} IN ({_levels_sql})", name=f"{col}_valid")


__all__ = [
    "TravelerProfile", "SearchConfig", "PriceWatch", "Source", "IngestionRun", "RawItem", "Lead",
    "PriceObservation", "Verification", "Score", "Trip", "TripComponent", "Notification",
    "Delivery", "SourceMetricsDaily", "AuditLog", "Airport", "Airline", "HotelProperty",
    "SystemState", "VERIFICATION_LEVELS", "LEAD_KINDS",
]


# ---------- profile & configuration ----------

class TravelerProfile(Base):
    """Single row (id=1). Free-form YAML-shaped document from references/traveler-profile.md.
    Never store payment cards, CVVs, passport numbers or loyalty passwords here."""
    __tablename__ = "traveler_profile"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)
    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    data: Mapped[dict] = mapped_column(nullable=False, server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = updated_at()


class SearchConfig(Base):
    __tablename__ = "search_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    data: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = updated_at()


class PriceWatch(Base):
    __tablename__ = "price_watch"
    __table_args__ = (CheckConstraint(f"kind IN ({_kinds_sql})", name="kind_valid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    origin: Mapped[str | None] = mapped_column(String(8))           # IATA airport/city code
    destination: Mapped[str | None] = mapped_column(String(64))
    hotel_property_id: Mapped[int | None] = mapped_column(ForeignKey("hotel_property.id", ondelete="SET NULL"))
    date_from: Mapped[date | None] = mapped_column(Date)
    date_to: Mapped[date | None] = mapped_column(Date)
    cabin: Mapped[str | None] = mapped_column(String(24))
    travelers: Mapped[int | None] = mapped_column(SmallInteger)      # never assume a fixed party size
    max_price: Mapped[Decimal | None]
    currency: Mapped[str] = mapped_column(String(3), server_default="USD")
    notes: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    last_checked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at()


# ---------- sources & ingestion ----------

class Source(Base):
    """Static fields are synced from config/sources.yaml; runtime fields live only here."""
    __tablename__ = "source"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)     # registry key, e.g. the_flight_deal
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32))
    type: Mapped[str] = mapped_column(String(32))
    url: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    priority: Mapped[str] = mapped_column(String(16), server_default="normal")
    poll_minutes: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), server_default="likely")
    config: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))
    in_registry: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # runtime
    last_success_at: Mapped[datetime | None]
    last_error_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    reliability_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = updated_at()


class IngestionRun(Base):
    __tablename__ = "ingestion_run"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'ok', 'error', 'skipped')", name="status_valid"),
        Index("ix_ingestion_run_source_started", "source_id", "started_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = created_at()
    finished_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(16), server_default="running")
    items_fetched: Mapped[int] = mapped_column(Integer, server_default="0")
    leads_created: Mapped[int] = mapped_column(Integer, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)


class RawItem(Base):
    """Permitted excerpt only (not full copyrighted pages) + hash for dedupe. Untrusted content."""
    __tablename__ = "raw_item"
    __table_args__ = (
        UniqueConstraint("source_id", "content_hash", name="uq_raw_item_source_hash"),
        Index("ix_raw_item_source_fetched", "source_id", "fetched_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"))
    ingestion_run_id: Mapped[int | None] = mapped_column(ForeignKey("ingestion_run.id", ondelete="SET NULL"))
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    excerpt: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))   # metadata: categories, sender, links
    published_at: Mapped[datetime | None]
    fetched_at: Mapped[datetime] = created_at()


# ---------- leads, prices, verification, scores ----------

class Lead(Base):
    """A normalized opportunity. Leads are not deals until verified."""
    __tablename__ = "lead"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_kinds_sql})", name="kind_valid"),
        _level_check(),
        Index("ix_lead_route", "origin", "destination"),
        Index("ix_lead_last_seen", "last_seen_at"),
        Index("ix_lead_route_key_seen", "route_key", "last_seen_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)   # dedupe key
    source_id: Mapped[str | None] = mapped_column(ForeignKey("source.id", ondelete="SET NULL"))
    raw_item_id: Mapped[int | None] = mapped_column(ForeignKey("raw_item.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(Text)
    origin: Mapped[str | None] = mapped_column(String(8))
    destination: Mapped[str | None] = mapped_column(String(64))
    hotel_property_id: Mapped[int | None] = mapped_column(ForeignKey("hotel_property.id", ondelete="SET NULL"))
    cabin: Mapped[str | None] = mapped_column(String(24))
    room_category: Mapped[str | None] = mapped_column(String(100))
    depart_date: Mapped[date | None] = mapped_column(Date)
    return_date: Mapped[date | None] = mapped_column(Date)
    travel_window: Mapped[str | None] = mapped_column(Text)            # e.g. "Jan–Mar 2027" when dates are ranges
    travelers: Mapped[int | None] = mapped_column(SmallInteger)
    price: Mapped[Decimal | None]
    currency: Mapped[str | None] = mapped_column(String(3))
    usd_amount: Mapped[Decimal | None]
    price_is_per_person: Mapped[bool | None] = mapped_column(Boolean)
    verification_level: Mapped[str] = mapped_column(String(24), server_default="advertised")
    url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), server_default="new")   # new/verifying/live/expired/rejected
    route_key: Mapped[str | None] = mapped_column(String(128))         # same key as price_observation
    canonical_lead_id: Mapped[int | None] = mapped_column(              # set when this lead duplicates another
        ForeignKey("lead.id", ondelete="SET NULL"), index=True)
    normalized_at: Mapped[datetime | None]
    details: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))
    first_seen_at: Mapped[datetime] = created_at()
    last_seen_at: Mapped[datetime] = created_at()
    expires_at: Mapped[datetime | None]


class PriceObservation(Base):
    """Every price ever seen, from day one: this is the history baseline."""
    __tablename__ = "price_observation"
    __table_args__ = (
        _level_check(),
        Index("ix_price_observation_route_observed", "route_key", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("lead.id", ondelete="SET NULL"), index=True)
    source_id: Mapped[str | None] = mapped_column(ForeignKey("source.id", ondelete="SET NULL"))
    route_key: Mapped[str] = mapped_column(String(128))   # e.g. flight:ATL-NRT:business:RT
    observed_at: Mapped[datetime] = created_at()
    price: Mapped[Decimal]
    currency: Mapped[str] = mapped_column(String(3))
    usd_amount: Mapped[Decimal | None]
    fx_rate: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))   # ECB reference rate used
    fx_date: Mapped[date | None] = mapped_column(Date)
    verification_level: Mapped[str] = mapped_column(String(24))
    is_estimate: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))  # e.g. Google "typical price"
    depart_date: Mapped[date | None] = mapped_column(Date)
    return_date: Mapped[date | None] = mapped_column(Date)
    details: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))


class Verification(Base):
    __tablename__ = "verification"
    __table_args__ = (_level_check("level"), Index("ix_verification_lead_checked", "lead_id", "checked_at"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    level: Mapped[str] = mapped_column(String(24))
    checked_at: Mapped[datetime] = created_at()
    checked_via: Mapped[str] = mapped_column(String(64))
    found: Mapped[bool] = mapped_column(Boolean)                 # "not found on re-check" is a result
    price_total: Mapped[Decimal | None]
    currency: Mapped[str | None] = mapped_column(String(3))
    includes_taxes: Mapped[bool | None] = mapped_column(Boolean)
    quota_spent: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    notes: Mapped[str | None] = mapped_column(Text)
    raw: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))


class Score(Base):
    __tablename__ = "score"
    __table_args__ = (
        CheckConstraint("deal BETWEEN 0 AND 100 AND opportunity BETWEEN 0 AND 100 "
                        "AND drop_everything BETWEEN 0 AND 100", name="range"),
        Index("ix_score_lead_scored", "lead_id", "scored_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("lead.id", ondelete="CASCADE"))
    deal: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    opportunity: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    drop_everything: Mapped[Decimal] = mapped_column(Numeric(4, 1))
    priority: Mapped[str] = mapped_column(String(24))
    inputs: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))
    notes: Mapped[dict] = mapped_column(server_default=text("'[]'::jsonb"))
    scored_at: Mapped[datetime] = created_at()


# ---------- trips ----------

class Trip(Base):
    __tablename__ = "trip"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("lead.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), server_default="draft")
    travelers: Mapped[int | None] = mapped_column(SmallInteger)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    confirmed_total: Mapped[Decimal | None]
    estimated_total: Mapped[Decimal | None]
    currency: Mapped[str] = mapped_column(String(3), server_default="USD")
    notes: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))   # request, unpriced items, quota
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = updated_at()
    components: Mapped[list["TripComponent"]] = relationship(back_populates="trip", cascade="all, delete-orphan",
                                                             order_by="TripComponent.position")


class TripComponent(Base):
    __tablename__ = "trip_component"
    __table_args__ = (_level_check(),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trip.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    kind: Mapped[str] = mapped_column(String(24))   # flight/positioning/hotel/ground/fee/activity/insurance
    description: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal | None]
    currency: Mapped[str | None] = mapped_column(String(3))
    is_estimate: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    verification_level: Mapped[str] = mapped_column(String(24), server_default="unverified")
    url: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))   # basis, per-person, samples
    trip: Mapped[Trip] = relationship(back_populates="components")


# ---------- notifications ----------

class Notification(Base):
    __tablename__ = "notification"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("lead.id", ondelete="SET NULL"), index=True)
    band: Mapped[str] = mapped_column(String(24))       # priority band from scoring
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    suppressed_reason: Mapped[str | None] = mapped_column(Text)   # quiet hours, duplicate, ...
    is_test: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = created_at()


class Delivery(Base):
    __tablename__ = "delivery"
    __table_args__ = (CheckConstraint("status IN ('pending', 'sent', 'failed')", name="status_valid"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    notification_id: Mapped[int] = mapped_column(ForeignKey("notification.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(16))    # discord/telegram/email
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    attempted_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(Text)


# ---------- metrics & audit ----------

class SourceMetricsDaily(Base):
    __tablename__ = "source_metrics_daily"
    source_id: Mapped[str] = mapped_column(ForeignKey("source.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    items: Mapped[int] = mapped_column(Integer, server_default="0")
    leads: Mapped[int] = mapped_column(Integer, server_default="0")
    verified_leads: Mapped[int] = mapped_column(Integer, server_default="0")
    alerts: Mapped[int] = mapped_column(Integer, server_default="0")
    errors: Mapped[int] = mapped_column(Integer, server_default="0")


class AuditLog(Base):
    """Profile changes, watch changes, source toggles, notifications sent."""
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_at", "at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = created_at()
    actor: Mapped[str] = mapped_column(String(32))      # mcp / admin / scheduler / system
    action: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))


# ---------- reference data ----------

class Airport(Base):
    """Loaded from app/data/airports.csv (OurAirports, public domain) when the file changes."""
    __tablename__ = "airport"
    iata: Mapped[str] = mapped_column(String(3), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    type: Mapped[str | None] = mapped_column(String(16))
    place_code: Mapped[str | None] = mapped_column(String(3), index=True)   # IATA metro code or own code
    city: Mapped[str | None] = mapped_column(Text)
    country: Mapped[str | None] = mapped_column(String(2))
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    tz: Mapped[str | None] = mapped_column(String(64))


class Airline(Base):
    __tablename__ = "airline"
    iata: Mapped[str] = mapped_column(String(3), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    alliance: Mapped[str | None] = mapped_column(String(32))
    country: Mapped[str | None] = mapped_column(String(2))


class HotelProperty(Base):
    __tablename__ = "hotel_property"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    brand: Mapped[str | None] = mapped_column(String(100))
    city: Mapped[str | None] = mapped_column(Text)
    country: Mapped[str | None] = mapped_column(String(2))
    category: Mapped[str | None] = mapped_column(String(32))   # five_star, ultra_luxury, villa, ...
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    external_ids: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))


class SystemState(Base):
    """Small key/value store: scheduler heartbeat, backup status, quota counters."""
    __tablename__ = "system_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(server_default=text("'{}'::jsonb"))
    updated_at: Mapped[datetime] = updated_at()
