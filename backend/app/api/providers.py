"""On-demand provider searches (admin only, LAN/tailnet). Each call spends limited quota."""
from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.core.security import require_admin_token
from app.database.session import get_db
from app.providers import serpapi

router = APIRouter(prefix="/admin/providers", tags=["providers"], dependencies=[Depends(require_admin_token)])


class FlightSearch(BaseModel):
    origin: str = Field(pattern=r"^[A-Za-z]{3}$")
    destination: str = Field(pattern=r"^[A-Za-z]{3}$")
    outbound_date: date
    return_date: date | None = None
    cabin: Literal["economy", "premium_economy", "business", "first"] = "economy"
    adults: int = Field(1, ge=1, le=9)
    currency: str = Field("USD", pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def _dates(self):
        if self.outbound_date < date.today():
            raise ValueError("outbound_date is in the past")
        if self.return_date and self.return_date < self.outbound_date:
            raise ValueError("return_date is before outbound_date")
        return self


class HotelSearch(BaseModel):
    q: str = Field(min_length=2, max_length=200)
    check_in: date
    check_out: date
    adults: int = Field(2, ge=1, le=9)
    currency: str = Field("USD", pattern=r"^[A-Z]{3}$")
    hotel_class: list[Literal[2, 3, 4, 5]] | None = None

    @model_validator(mode="after")
    def _dates(self):
        if self.check_in < date.today():
            raise ValueError("check_in is in the past")
        if self.check_out <= self.check_in:
            raise ValueError("check_out must be after check_in")
        return self


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except serpapi.ProviderNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except serpapi.QuotaExceeded as exc:
        raise HTTPException(429, str(exc))
    except serpapi.ProviderError as exc:
        raise HTTPException(502, str(exc))


@router.get("/serpapi/quota")
def serpapi_quota(db: Session = Depends(get_db)) -> dict:
    return serpapi.quota_status(db)


@router.post("/serpapi/flights")
def serpapi_flights(req: FlightSearch, db: Session = Depends(get_db)) -> dict:
    return _call(serpapi.search_flights, db, req.origin, req.destination, req.outbound_date, req.return_date,
                 req.cabin, req.adults, req.currency)


@router.post("/serpapi/hotels")
def serpapi_hotels(req: HotelSearch, db: Session = Depends(get_db)) -> dict:
    return _call(serpapi.search_hotels, db, req.q, req.check_in, req.check_out, req.adults, req.currency,
                 list(req.hotel_class) if req.hotel_class else None)
