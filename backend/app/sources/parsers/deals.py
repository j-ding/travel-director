"""Deal-text parsers. They extract *advertised* leads only; nothing here is a verified price.

- parse_flight_deal_title: The Flight Deal's consistent title format (checked against the live feed, Dec 2026).
- parse_deal_line: tolerant generic parser for "X to Y for $N" style lines (Secret Flying-style titles,
  Reddit posts, newsletter lines). Best effort: unmatched text simply yields no lead.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from app.sources.base import LeadIn

CABIN_WORDS = [
    ("first", re.compile(r"\bfirst[- ]class\b|\bfirst\b(?=\s*\))", re.I)),
    ("business", re.compile(r"\bbusiness(?:[- ]class)?\b|\bpolaris\b|\bdelta one\b|\bclub world\b|\bqsuites?\b", re.I)),
    ("premium_economy", re.compile(r"\bpremium[- ]economy\b|\bpremium select\b|\bcomfort\+|\bpremium plus\b", re.I)),
    ("economy", re.compile(r"\beconomy\b|\bcoach\b|\bmain cabin\b", re.I)),
]
SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "C$": "CAD", "CA$": "CAD", "A$": "AUD", "AU$": "AUD"}
CURRENCY_CODES = {"USD", "CAD", "EUR", "GBP", "AUD", "NZD", "JPY", "CHF", "SEK", "NOK", "DKK", "SGD", "HKD", "MXN"}
SEP = r"\s+[–—-]\s+"


def cabin_of(text: str) -> str | None:
    for cabin, rx in CABIN_WORDS:
        if rx.search(text):
            return cabin
    return None


def money(raw: str) -> Decimal | None:
    try:
        v = Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None
    return v if Decimal("1") <= v < Decimal("1000000") else None


def split_place(text: str) -> tuple[str, str | None]:
    text = text.strip().strip(".")
    if "," in text:
        city, country = text.rsplit(",", 1)
        return city.strip(), country.strip() or None
    return text, None


# ---------------- The Flight Deal ----------------
_TFD = re.compile(
    rf"^(?P<carrier>[^:]{{2,60}}):\s*(?P<origin>.+?){SEP}(?P<dest>.+?)\.\s+(?P<prices>\$[\d,]+.*?)\.\s+"
    r"(?P<trip>Roundtrip|One[- ]?way)", re.I)
_TFD_PRICE = re.compile(r"\$([\d,]+(?:\.\d{2})?)(?:\s*\(([^)]+)\))?")


def parse_flight_deal_title(title: str, url: str | None = None) -> list[LeadIn]:
    m = _TFD.search(title or "")
    if not m:
        return []
    dest_city, dest_country = split_place(m["dest"])
    trip = "rt" if m["trip"].lower().startswith("round") else "ow"
    by_cabin: dict[str, list[dict]] = {}
    for amount, label in _TFD_PRICE.findall(m["prices"]):
        price = money(amount)
        if price is None:
            continue
        label = (label or "").strip()
        cabin = cabin_of(label) or "economy"
        by_cabin.setdefault(cabin, []).append({"label": label or None, "price": str(price),
                                               "basic_economy": "basic" in label.lower()})
    leads = []
    for cabin, fares in by_cabin.items():
        best = min(fares, key=lambda f: Decimal(f["price"]))
        leads.append(LeadIn(
            kind="flight", title=title.strip(), price=Decimal(best["price"]), currency="USD", cabin=cabin,
            origin_city=m["origin"].strip(), destination_city=dest_city, destination_country=dest_country,
            carrier=m["carrier"].strip(), trip_type=trip, url=url,
            details={"fares": fares, "includes_taxes": "including all taxes" in title.lower(),
                     "basic_economy_only": all(f["basic_economy"] for f in fares)},
        ))
    return leads


# ---------------- generic deal lines ----------------
_PRICE = re.compile(
    r"(?P<sym>US\$|CA\$|AU\$|C\$|A\$|[$€£])\s?(?P<a1>\d[\d,]*(?:\.\d{1,2})?)(?:\s*(?P<code1>[A-Z]{3})\b)?"
    r"|(?P<code2>[A-Z]{3})\s?(?P<a2>\d[\d,]*(?:\.\d{1,2})?)\b"
    r"|(?P<a3>\d[\d,]*(?:\.\d{1,2})?)\s?(?P<code3>[A-Z]{3})\b")
_ROUTE = re.compile(
    r"(?:\bfrom\s+)?(?P<origin>[A-Z][\w .'’()-]*?(?:,\s*[A-Z][\w .'’-]*?)?)\s+(?:to|→|->|–|—)\s+"
    r"(?P<dest>[A-Z][\w .'’()-]*?(?:,\s*[A-Z][\w .'’-]*?)?)"
    r"(?=\s+(?:for|from|in|at|on|starting|\$|€|£|-|–|—|\(|\|)|\s*[:.,|(]|\s*$)")
_LEADING_NOISE = re.compile(r"^(?:\[[^\]]*\]\s*)*(?:(?:error|mistake)\s+fare|deal|alert|sale|hot|new|update)\s*[:!–—-]\s*", re.I)
_HOTEL_HINT = re.compile(r"\b(?:hotel|resort|villa|suite|per night|/night|a night|nights?\b|all[- ]inclusive|lodge|ryokan)\b", re.I)
_FLIGHT_HINT = re.compile(r"\b(?:flights?|fare|roundtrip|round[- ]trip|one[- ]way|non[- ]?stop|airlines?|class)\b|\bto\b", re.I)
_ORIGIN_NOISE = re.compile(r"^(?:non[- ]?stop|cheap|business class|first class|premium economy|economy|flights?|"
                           r"(?:error|mistake) fare)\s+(?:flights?\s+)?(?:from\s+)?", re.I)


def _price(text: str) -> tuple[Decimal | None, str | None, bool]:
    for m in _PRICE.finditer(text):
        if m["a1"]:
            code = m["code1"] if m["code1"] in CURRENCY_CODES else None
            return money(m["a1"]), code or SYMBOLS.get(m["sym"], "USD"), code is None and m["sym"] == "$"
        code = m["code2"] or m["code3"]
        if code in CURRENCY_CODES:
            return money(m["a2"] or m["a3"]), code, False
    return None, None, False


def parse_deal_line(text: str, url: str | None = None, default_kind: str | None = None) -> list[LeadIn]:
    line = " ".join((text or "").split())
    if len(line) < 12 or len(line) > 400:
        return []
    price, currency, assumed = _price(line)
    if price is None:
        return []
    body = _LEADING_NOISE.sub("", line)
    is_error_fare = bool(re.search(r"\b(?:error|mistake)\s+fare\b", line, re.I))
    kind = default_kind or ("hotel" if _HOTEL_HINT.search(line) and not re.search(r"\bflights?\b", line, re.I)
                            else "flight" if _FLIGHT_HINT.search(line) else None)
    if kind is None:
        return []
    details: dict = {"raw_line": line[:300]}
    if assumed:
        details["currency_assumed"] = True
    if is_error_fare:
        details["claimed_error_fare"] = True
    if kind == "flight":
        r = _ROUTE.search(body)
        if not r:
            return []
        origin = _ORIGIN_NOISE.sub("", r["origin"]).strip()
        dest_city, dest_country = split_place(r["dest"])
        trip = "ow" if re.search(r"\bone[- ]way\b", line, re.I) else \
               "rt" if re.search(r"\bround[- ]?trip\b|\breturn\b|\bRT\b", line, re.I) else None
        return [LeadIn(kind="flight", title=line[:300], price=price, currency=currency,
                       cabin=cabin_of(line) or "economy", origin_city=split_place(origin)[0],
                       destination_city=dest_city, destination_country=dest_country, trip_type=trip,
                       url=url, details=details)]
    per_night = bool(re.search(r"per night|/night|a night|/nt\b", line, re.I))
    details["price_basis"] = "per_night" if per_night else "unknown"
    return [LeadIn(kind="hotel", title=line[:300], price=price, currency=currency, url=url,
                   price_is_per_person=None, details=details)]


def parse_text_block(text: str, url: str | None = None, max_leads: int = 25) -> list[LeadIn]:
    """Newsletter body: try each line; dedupe identical (route, price) pairs."""
    seen, out = set(), []
    for line in (text or "").splitlines():
        for lead in parse_deal_line(line, url):
            key = (lead.kind, lead.origin_city, lead.destination_city, lead.price, lead.currency)
            if key not in seen:
                seen.add(key)
                out.append(lead)
        if len(out) >= max_leads:
            break
    return out
