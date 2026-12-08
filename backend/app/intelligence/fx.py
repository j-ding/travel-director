"""ECB euro reference rates (free, no key), refreshed daily. Every conversion records the rate and date."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SystemState
from app.sources.http import http_client

log = logging.getLogger(__name__)
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
KEY = "fx:ecb"
MAX_AGE_DAYS = 7   # older rates are not used for conversion


def refresh_rates(db: Session) -> dict:
    with http_client() as c:
        r = c.get(ECB_URL)
        r.raise_for_status()
    root = ET.fromstring(r.content)
    day, rates = None, {"EUR": "1"}
    for el in root.iter():
        if el.tag.endswith("Cube") and el.get("time"):
            day = el.get("time")
        if el.tag.endswith("Cube") and el.get("currency"):
            rates[el.get("currency")] = el.get("rate")
    if not day or "USD" not in rates:
        raise ValueError("ECB response had no date or no USD rate")
    value = {"date": day, "rates": rates, "fetched_at": datetime.now(timezone.utc).isoformat()}
    stmt = insert(SystemState).values(key=KEY, value=value)
    db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": stmt.excluded.value}))
    db.commit()
    return {"date": day, "currencies": len(rates)}


def usd_factor(db: Session, currency: str | None) -> tuple[Decimal, date] | None:
    """Multiplier currency->USD and the ECB date it came from, or None if unknown/stale."""
    if not currency:
        return None
    if currency == "USD":
        return Decimal(1), datetime.now(timezone.utc).date()
    row = db.scalar(select(SystemState).where(SystemState.key == KEY))
    if row is None:
        return None
    rates, day = row.value.get("rates", {}), date.fromisoformat(row.value["date"])
    if (datetime.now(timezone.utc).date() - day).days > MAX_AGE_DAYS or currency not in rates:
        return None
    factor = Decimal(rates["USD"]) / Decimal(rates[currency])
    return factor.quantize(Decimal("0.00000001")), day


def to_usd(amount: Decimal, factor: Decimal) -> Decimal:
    return (amount * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
