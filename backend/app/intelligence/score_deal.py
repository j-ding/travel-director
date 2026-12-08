#!/usr/bin/env python3
"""Travel Director scoring: Deal, Opportunity and Drop Everything scores (0-100).

Usage:
  python3 score_deal.py --json '{"price": 1250, "comparable_price": 4000, ...}'
  python3 score_deal.py --file opportunity.json
  python3 score_deal.py --example        # prints a sample input

Standard library only. See references/scoring-system.md for the rubric.
The same module is meant to be imported by the backend (backend/app/intelligence).
"""
from __future__ import annotations

import argparse
import json
import sys

VERIFICATION_CONFIDENCE = {  # share of the 10 data-confidence points
    "confirmed_bookable": 1.0,
    "live_checkout": 0.9,
    "search_result": 0.7,
    "advertised": 0.2,
    "unverified": 0.0,
}
VERIFIED_LEVELS = {"search_result", "live_checkout", "confirmed_bookable"}

LUXURY_POINTS = {  # out of 15
    "first": 15, "business": 12, "premium_economy": 6, "economy": 0,
    "ultra_luxury": 15, "five_star": 12, "four_star": 6, "standard": 0,
}
AVAILABILITY_POINTS = {"many_dates": 10, "some_dates": 7, "few_dates": 4, "single_date": 2, "unknown": 2}
TERMS_POINTS = {"refundable": 5, "changeable": 4, "partial": 2, "nonrefundable": 1, "unknown": 1}

PRIORITY_BANDS = [
    (90, "DROP EVERYTHING"),
    (80, "EXCEPTIONAL"),
    (65, "STRONG"),
    (45, "INTERESTING"),
    (0, "LOW PRIORITY"),
]

OPPORTUNITY_FACTORS = {  # each rated 0-10 by Claude/backend; weights sum to 1
    "destination_appeal": 0.20,
    "experience_quality": 0.20,   # cabin or accommodation quality actually received
    "trip_cost_value": 0.15,      # complete-trip affordability, not headline
    "season_weather": 0.10,
    "logistics": 0.10,            # routing, positioning, transfers
    "duration_fit": 0.10,
    "preference_fit": 0.15,       # traveler profile match
}


def _clamp(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


def _scale(value: float, full_at: float) -> float:
    """0 at 0, 1 at full_at, linear, clamped."""
    if full_at <= 0:
        return 0.0
    return max(0.0, min(1.0, value / full_at))


def deal_score(o: dict) -> tuple[float, list[str]]:
    notes: list[str] = []
    price = float(o["price"])
    history = o.get("history") or {}
    medians = [history.get(k) for k in ("median_90d", "median_365d", "seasonal_baseline", "median_30d")]
    medians = [float(m) for m in medians if m]
    comparable = o.get("comparable_price")

    # Historical anomaly (25): needs real history.
    if medians:
        baseline = medians[0]
        drop = (baseline - price) / baseline
        hist = 25 * _scale(drop, 0.6)  # 60% under the historical median = full marks
    else:
        hist = 0.0
        notes.append("No historical data: historical-anomaly points withheld.")

    ref = comparable or (medians[0] if medians else None)
    if ref:
        ref = float(ref)
        savings = max(0.0, ref - price)
        pct = savings / ref
        absolute = 20 * _scale(savings, 3000)   # $3,000 saved = full marks
        relative = 15 * _scale(pct, 0.7)        # 70% off = full marks
    else:
        absolute = relative = 0.0
        notes.append("No comparable price: savings cannot be measured.")

    luxury = LUXURY_POINTS.get(o.get("tier", "economy"), 0)
    avail = AVAILABILITY_POINTS.get(o.get("availability", "unknown"), 2)
    terms = TERMS_POINTS.get(o.get("terms", "unknown"), 1)

    level = o.get("verification_level", "unverified")
    conf = 10 * VERIFICATION_CONFIDENCE.get(level, 0.0)
    if not medians:
        conf *= 0.7
    if o.get("comparable_source") is None and comparable:
        conf *= 0.8
        notes.append("Comparable price has no cited source: confidence reduced.")

    score = hist + absolute + relative + luxury + avail + terms + conf
    if o.get("misleading_headline"):
        score = min(score, 40)
        notes.append("Misleading headline price: Deal Score capped at 40.")
    if o.get("mandatory_costs_missing"):
        score = min(score, 60)
        notes.append("Known mandatory costs not included: Deal Score capped at 60.")
    return round(_clamp(score), 1), notes


def opportunity_score(o: dict) -> tuple[float, list[str]]:
    notes: list[str] = []
    f = o.get("opportunity") or {}
    total = 0.0
    missing = []
    for key, weight in OPPORTUNITY_FACTORS.items():
        if key in f:
            total += weight * _clamp(float(f[key]), 0, 10) * 10
        else:
            total += weight * 50  # neutral when unknown
            missing.append(key)
    if missing:
        notes.append("Neutral (5/10) assumed for: " + ", ".join(missing))
    if o.get("entry_ok") is False:
        total = min(total, 30)
        notes.append("Entry requirements not satisfiable in time: Opportunity capped at 30.")
    return round(_clamp(total), 1), notes


def drop_everything_score(o: dict, deal: float, opp: float) -> tuple[float, list[str]]:
    notes: list[str] = []
    urgency = _clamp(float(o.get("urgency", 50)))  # 0-100: how time-sensitive
    score = 0.45 * deal + 0.40 * opp + 0.15 * urgency

    level = o.get("verification_level", "unverified")
    if level not in VERIFIED_LEVELS:
        score = min(score, 79)
        notes.append("Not independently verified: capped at STRONG (79).")
    if o.get("verification_stale"):
        score = min(score, 89)
        notes.append("Verification is stale: re-check before any DROP EVERYTHING alert.")
    if opp < 40:
        score = min(score, 64)
        notes.append("Weak travel experience: cheap alone can't rank highly (capped at 64).")
    if o.get("feasible") is False:
        score = min(score, 44)
        notes.append("Not realistically takeable: capped at LOW PRIORITY.")
    return round(_clamp(score), 1), notes


def priority(score: float) -> str:
    for floor, label in PRIORITY_BANDS:
        if score >= floor:
            return label
    return "LOW PRIORITY"


def score(o: dict) -> dict:
    d, dn = deal_score(o)
    op, on = opportunity_score(o)
    de, en = drop_everything_score(o, d, op)
    return {
        "deal_score": d,
        "opportunity_score": op,
        "drop_everything_score": de,
        "priority": priority(de),
        "notes": dn + on + en,
    }


EXAMPLE = {
    "_comment": "Illustrative mock input, not a real deal",
    "price": 1250,
    "comparable_price": 4000,
    "comparable_source": "Google Flights typical range for route/cabin/month",
    "history": {"median_90d": 3800},
    "tier": "business",
    "availability": "some_dates",
    "terms": "changeable",
    "verification_level": "search_result",
    "urgency": 80,
    "feasible": True,
    "entry_ok": True,
    "opportunity": {
        "destination_appeal": 9, "experience_quality": 9, "trip_cost_value": 8,
        "season_weather": 7, "logistics": 7, "duration_fit": 8, "preference_fit": 8,
    },
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--json", help="opportunity as a JSON string")
    g.add_argument("--file", help="path to a JSON file")
    g.add_argument("--example", action="store_true", help="print an example input")
    a = p.parse_args(argv)
    if a.example:
        print(json.dumps(EXAMPLE, indent=2))
        return 0
    raw = a.json if a.json else open(a.file, encoding="utf-8").read()
    o = json.loads(raw)
    if "price" not in o:
        print("error: 'price' is required", file=sys.stderr)
        return 2
    print(json.dumps(score(o), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
