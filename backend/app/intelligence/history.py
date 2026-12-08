"""Price history per route key. Baselines need real samples; too few means no baseline (never invented).

Caveat recorded in every answer: most observations come from deal sources, which skew low, so
deal-site medians understate normal prices (anomaly scores come out conservative, not inflated).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PriceObservation

MIN_SAMPLES = 5
GOOGLE_ESTIMATE_MAX_AGE_DAYS = 60


def route_history(db: Session, route_key: str, exclude_lead_ids: set[int] | None = None) -> dict:
    now = datetime.now(timezone.utc)
    rows = db.execute(select(PriceObservation.usd_amount, PriceObservation.observed_at, PriceObservation.lead_id,
                             PriceObservation.is_estimate, PriceObservation.verification_level,
                             PriceObservation.details)
                      .where(PriceObservation.route_key == route_key, PriceObservation.usd_amount.is_not(None),
                             PriceObservation.observed_at >= now - timedelta(days=400))).all()
    exclude = exclude_lead_ids or set()
    actual = [r for r in rows if not r.is_estimate and (r.lead_id is None or r.lead_id not in exclude)]

    def med(days: int) -> tuple[float | None, int]:
        xs = [float(r.usd_amount) for r in actual if r.observed_at >= now - timedelta(days=days)]
        return (round(median(xs), 2) if len(xs) >= MIN_SAMPLES else None), len(xs)

    m30, n30 = med(30)
    m90, n90 = med(90)
    m365, n365 = med(365)
    month = now.month
    seasonal = [float(r.usd_amount) for r in actual
                if r.observed_at.month == month and r.observed_at < now - timedelta(days=300)]
    estimates = sorted((r for r in rows if r.is_estimate
                        and r.observed_at >= now - timedelta(days=GOOGLE_ESTIMATE_MAX_AGE_DAYS)),
                       key=lambda r: r.observed_at, reverse=True)
    google = None
    if estimates:
        e = estimates[0]
        google = {"midpoint": float(e.usd_amount), "range": (e.details or {}).get("range"),
                  "observed_at": e.observed_at.isoformat()}
    levels: dict[str, int] = {}
    for r in actual:
        levels[r.verification_level] = levels.get(r.verification_level, 0) + 1
    return {
        "route_key": route_key,
        "samples": {"30d": n30, "90d": n90, "365d": n365, "by_level": levels},
        "median_30d": m30, "median_90d": m90, "median_365d": m365,
        "seasonal_baseline": round(median(seasonal), 2) if len(seasonal) >= MIN_SAMPLES else None,
        "min_365d": round(min(float(r.usd_amount) for r in actual), 2) if actual else None,
        "google_typical_estimate": google,
        "min_samples_for_baseline": MIN_SAMPLES,
        "caveat": "Mostly deal-source prices, which skew low; medians understate normal fares.",
    }
