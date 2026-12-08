"""City name -> place code (IATA metro or airport) resolution.

Place codes keep history consistent across sources: a feed's "New York" and a SerpApi search from
JFK both land on NYC. Metro codes are standard IATA city codes; everything else is the airport code.
Resolution never guesses: ambiguous names (e.g. "Portland" with no country) stay unresolved.
"""
from __future__ import annotations

import csv
import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"

# IATA metropolitan-area codes -> airports (only airports present in the dataset are used).
METROS: dict[str, list[str]] = {
    "NYC": ["JFK", "EWR", "LGA"], "WAS": ["IAD", "DCA", "BWI"], "CHI": ["ORD", "MDW"],
    "HOU": ["IAH", "HOU"], "DFW": ["DFW", "DAL"], "ORL": ["MCO", "SFB"],
    "YTO": ["YYZ", "YTZ"], "YMQ": ["YUL"], "MEX": ["MEX", "NLU"],
    "SAO": ["GRU", "CGH", "VCP"], "RIO": ["GIG", "SDU"], "BUE": ["EZE", "AEP"],
    "LON": ["LHR", "LGW", "STN", "LTN", "LCY", "SEN"], "PAR": ["CDG", "ORY", "BVA"],
    "MIL": ["MXP", "LIN", "BGY"], "ROM": ["FCO", "CIA"], "STO": ["ARN", "BMA", "NYO"],
    "REK": ["KEF", "RKV"], "MOW": ["SVO", "DME", "VKO"], "DXB": ["DXB", "DWC"],
    "TYO": ["HND", "NRT"], "OSA": ["KIX", "ITM", "UKB"], "SEL": ["ICN", "GMP"],
    "BJS": ["PEK", "PKX"], "SHA": ["PVG", "SHA"], "BKK": ["BKK", "DMK"], "TPE": ["TPE", "TSA"],
    "JKT": ["CGK", "HLP"],
}

# Curated names that the airport data's municipality field doesn't match well (normalized key -> code).
CITY_ALIASES: dict[str, str] = {
    "new york": "NYC", "new york city": "NYC", "nyc": "NYC", "washington": "WAS", "washington dc": "WAS",
    "chicago": "CHI", "houston": "HOU", "dallas": "DFW", "dallas fort worth": "DFW", "orlando": "ORL",
    "toronto": "YTO", "montreal": "YMQ", "mexico city": "MEX", "sao paulo": "SAO", "rio de janeiro": "RIO",
    "rio": "RIO", "buenos aires": "BUE", "london": "LON", "paris": "PAR", "milan": "MIL", "rome": "ROM",
    "stockholm": "STO", "reykjavik": "REK", "moscow": "MOW", "dubai": "DXB", "tokyo": "TYO", "osaka": "OSA",
    "seoul": "SEL", "beijing": "BJS", "shanghai": "SHA", "bangkok": "BKK", "taipei": "TPE", "jakarta": "JKT",
    "honolulu": "HNL", "frankfurt": "FRA", "athens": "ATH", "venice": "VCE", "nice": "NCE",
    "brussels": "BRU", "kuala lumpur": "KUL", "edinburgh": "EDI", "raleigh": "RDU", "raleigh durham": "RDU",
    "aruba": "AUA", "bali": "DPS", "denpasar": "DPS", "marrakech": "RAK", "marrakesh": "RAK",
    "seychelles": "SEZ", "mauritius": "MRU", "tahiti": "PPT", "papeete": "PPT", "fiji": "NAN", "nadi": "NAN",
    "maldives": "MLE", "male": "MLE", "saint maarten": "SXM", "sint maarten": "SXM", "saigon": "SGN",
    "ho chi minh city": "SGN", "hanoi": "HAN", "manila": "MNL", "cork": "ORK", "dublin": "DUB",
    "florence": "FLR", "naples": "NAP", "munich": "MUC", "berlin": "BER", "geneva": "GVA", "zurich": "ZRH",
    "vienna": "VIE", "prague": "PRG", "budapest": "BUD", "tel aviv": "TLV", "abu dhabi": "AUH",
    "phuket": "HKT", "montego bay": "MBJ", "cancun": "CUN", "punta cana": "PUJ", "doha": "DOH",
    "singapore": "SIN", "hong kong": "HKG", "lisbon": "LIS", "madrid": "MAD", "amsterdam": "AMS",
    "istanbul": "IST", "seattle": "SEA", "miami": "MIA", "atlanta": "ATL", "los angeles": "LAX",
    "san francisco": "SFO", "boston": "BOS", "maui": "OGG", "kahului": "OGG", "cape town": "CPT",
    "johannesburg": "JNB", "nairobi": "NBO", "sydney": "SYD", "melbourne": "MEL", "auckland": "AKL",
    "barcelona": "BCN", "new delhi": "DEL", "delhi": "DEL", "mumbai": "BOM", "bombay": "BOM",
    "lima": "LIM", "bogota": "BOG", "cairo": "CAI", "copenhagen": "CPH", "oslo": "OSL", "helsinki": "HEL",
}

COUNTRY_ALIASES = {"usa": "US", "us": "US", "united states of america": "US", "uk": "GB", "england": "GB",
                   "scotland": "GB", "great britain": "GB", "uae": "AE", "south korea": "KR", "korea": "KR",
                   "vietnam": "VN", "czechia": "CZ", "czech republic": "CZ", "turkey": "TR", "turkiye": "TR",
                   "russia": "RU", "taiwan": "TW", "the bahamas": "BS", "bahamas": "BS", "holland": "NL",
                   "sint maarten": "SX", "st maarten": "SX", "saint maarten": "SX"}


def norm(text: str | None) -> str:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\bd\.?\s?c\.?\b", "dc", s)
    s = re.sub(r"\bst\.?\s", "saint ", s)
    s = re.sub(r"[^a-z ]+", " ", s)
    return " ".join(s.split())


@dataclass(frozen=True)
class Airport:
    iata: str
    name: str
    city: str
    country: str
    type: str
    lat: float
    lon: float
    keywords: str


@dataclass
class Resolution:
    query: str
    code: str | None = None             # place code: metro or airport
    airports: list[str] = field(default_factory=list)
    country: str | None = None
    method: str = "unresolved"          # curated / municipality / airport_name / ambiguous / unresolved
    candidates: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"query": self.query, "code": self.code, "airports": self.airports, "country": self.country,
                "method": self.method, **({"candidates": self.candidates} if self.candidates else {})}


@lru_cache
def airports() -> dict[str, Airport]:
    with open(DATA / "airports.csv", encoding="utf-8", newline="") as f:
        return {r["iata"]: Airport(r["iata"], r["name"], r["city"], r["country"], r["type"],
                                   float(r["lat"]), float(r["lon"]), r["keywords"]) for r in csv.DictReader(f)}


def data_version() -> str:
    return hashlib.sha256((DATA / "airports.csv").read_bytes()).hexdigest()[:16]


@lru_cache
def _countries() -> dict[str, str]:
    out = dict(COUNTRY_ALIASES)
    with open(DATA / "countries.csv", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            out.setdefault(norm(r["name"]), r["code"])
    return out


@lru_cache
def _by_city() -> dict[str, list[Airport]]:
    idx: dict[str, list[Airport]] = {}
    for a in airports().values():
        if a.city:
            idx.setdefault(norm(a.city), []).append(a)
    return idx


@lru_cache
def _airport_to_metro() -> dict[str, str]:
    return {ap: metro for metro, aps in METROS.items() for ap in aps}


def country_code(name: str | None) -> str | None:
    if not name:
        return None
    hit = _countries().get(norm(name))          # aliases first: "UK" -> GB, "US" -> US
    if hit:
        return hit
    n = name.strip()
    return n.upper() if len(n) == 2 and n.isalpha() else None


def place_code(code: str) -> str:
    """Airport or metro code -> canonical place code (JFK -> NYC, ATL -> ATL)."""
    code = code.upper()
    return code if code in METROS else _airport_to_metro().get(code, code)


def airports_for(code: str) -> list[str]:
    code = code.upper()
    if code in METROS:
        return [a for a in METROS[code] if a in airports()]
    return [code] if code in airports() else []


def _country_of(code: str) -> str | None:
    aps = airports_for(code)
    return airports()[aps[0]].country if aps else None


def _done(q: str, code: str, method: str) -> Resolution:
    pc = place_code(code)
    return Resolution(q, pc, airports_for(pc), _country_of(pc), method)


def resolve(name: str | None, country_hint: str | None = None) -> Resolution:
    q = (name or "").strip()
    key = norm(q)
    cc = country_code(country_hint)
    if not key:
        return Resolution(q)
    if len(q) == 3 and q.isupper() and (q in METROS or q in airports()):
        return _done(q, q, "code")

    alias = CITY_ALIASES.get(key)
    if alias and (cc is None or _country_of(alias) == cc):
        return _done(q, alias, "curated")

    def pick(cands: list[Airport], method: str) -> Resolution | None:
        if cc:
            cands = [a for a in cands if a.country == cc]
        if not cands:
            return None
        for tier in ("large_airport", "medium_airport", "small_airport"):
            tier_c = [a for a in cands if a.type == tier]
            if tier_c:
                places = sorted({place_code(a.iata) for a in tier_c})
                if len(places) == 1:
                    return _done(q, places[0], method)
                return Resolution(q, method="ambiguous", candidates=places)
        return None

    r = pick(_by_city().get(key, []), "municipality")
    if r:
        return r
    rx = re.compile(rf"\b{re.escape(key)}\b")
    named = [a for a in airports().values() if a.type in ("large_airport", "medium_airport")
             and (rx.search(norm(a.name)) or rx.search(norm(a.keywords)))]
    return pick(named, "airport_name") or Resolution(q)


def distance_miles(a: str, b: str) -> float | None:
    """Great-circle miles between two place codes (a metro uses its first-listed airport)."""
    pa, pb = airports_for(a), airports_for(b)
    if not (pa and pb):
        return None
    x, y = airports()[pa[0]], airports()[pb[0]]
    la1, lo1, la2, lo2 = map(math.radians, (x.lat, x.lon, y.lat, y.lon))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return round(3958.8 * 2 * math.asin(math.sqrt(h)), 0)
