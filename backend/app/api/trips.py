"""Trip Architect endpoints (admin only). spend_quota=true lets a build spend up to 5 SerpApi searches."""
from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import require_admin_token
from app.database.session import get_db
from app.models import Trip
from app.providers import serpapi
from app.scouts.trip_architect import MAX_DATE_OPTIONS, TripError, alternatives, build_trip, trip_dict

router = APIRouter(prefix="/admin", tags=["trips"], dependencies=[Depends(require_admin_token)])


class DatePair(BaseModel):
    outbound_date: date
    return_date: date | None = None


class TripRequest(BaseModel):
    lead_id: int
    outbound_date: date | None = None
    return_date: date | None = None
    travelers: int | None = Field(None, ge=1, le=9)
    hotel_class: list[Literal[2, 3, 4, 5]] | None = None
    spend_quota: bool = False
    alt_dates: list[DatePair] = Field(default_factory=list, max_length=MAX_DATE_OPTIONS - 1)

    @model_validator(mode="after")
    def _dates(self):
        pairs = ([DatePair(outbound_date=self.outbound_date, return_date=self.return_date)]
                 if self.outbound_date else []) + self.alt_dates
        if self.alt_dates and not self.outbound_date:
            raise ValueError("alt_dates need a primary outbound_date")
        for p in pairs:
            if p.outbound_date < date.today():
                raise ValueError("dates must be in the future")
            if p.return_date and p.return_date < p.outbound_date:
                raise ValueError("return_date is before outbound_date")
        if self.return_date and not self.outbound_date:
            raise ValueError("return_date given without outbound_date")
        return self


@router.post("/trips")
def create_trip(req: TripRequest, db: Session = Depends(get_db)) -> dict:
    try:
        return build_trip(db, req.lead_id, req.outbound_date, req.return_date, req.travelers,
                          list(req.hotel_class) if req.hotel_class else None, req.spend_quota,
                          [(p.outbound_date, p.return_date) for p in req.alt_dates])
    except TripError as exc:
        raise HTTPException(422, str(exc))
    except serpapi.ProviderNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except serpapi.QuotaExceeded as exc:
        raise HTTPException(429, str(exc))
    except serpapi.ProviderError as exc:
        raise HTTPException(502, str(exc))


@router.get("/trips")
def list_trips(limit: int = 20, db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(select(Trip).order_by(Trip.created_at.desc()).limit(min(max(limit, 1), 200)))
    return [trip_dict(t) for t in rows]


@router.get("/trips/{trip_id}")
def get_trip(trip_id: int, db: Session = Depends(get_db)) -> dict:
    t = db.get(Trip, trip_id)
    if t is None:
        raise HTTPException(404, "unknown trip")
    return trip_dict(t)


@router.get("/leads/{lead_id}/alternatives")
def lead_alternatives(lead_id: int, days: int = 14, db: Session = Depends(get_db)) -> dict:
    """Other origins to the same destination, ranked by total cost from home. Spends no quota."""
    try:
        return alternatives(db, lead_id, days)
    except TripError as exc:
        raise HTTPException(422, str(exc))
