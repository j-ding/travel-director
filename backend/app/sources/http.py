"""Shared outbound HTTP: honest User-Agent, timeouts, robots.txt, conditional GET.

We identify ourselves truthfully and never try to defeat bot protection: if a site serves a
challenge page instead of a feed, the source is marked as failing and the user is told.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SystemState

USER_AGENT = "TravelDirector/0.3 (self-hosted personal deal reader; non-commercial)"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_robots: dict[str, tuple[float, RobotFileParser | None]] = {}
ROBOTS_TTL = 24 * 3600


def http_client() -> httpx.Client:
    """Tests monkeypatch this to inject httpx.MockTransport."""
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True)


def robots_allows(client: httpx.Client, url: str) -> bool:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    cached = _robots.get(base)
    if cached is None or time.time() - cached[0] > ROBOTS_TTL:
        rp: RobotFileParser | None = RobotFileParser()
        try:
            r = client.get(base + "/robots.txt")
            if r.status_code >= 400:
                rp = None                         # no robots.txt: allowed
            else:
                rp.parse(r.text.splitlines())
        except httpx.HTTPError:
            rp = None
        _robots[base] = cached = (time.time(), rp)
    rp = cached[1]
    return True if rp is None else rp.can_fetch(USER_AGENT, url)


def _cache_key(source_id: str) -> str:
    return f"http_cache:{source_id}"


def conditional_get(client: httpx.Client, db: Session, source_id: str, url: str) -> httpx.Response | None:
    """GET with ETag / Last-Modified. Returns None on 304 Not Modified."""
    state = db.scalar(select(SystemState).where(SystemState.key == _cache_key(source_id)))
    headers = {"Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8"}
    if state:
        if state.value.get("etag"):
            headers["If-None-Match"] = state.value["etag"]
        if state.value.get("last_modified"):
            headers["If-Modified-Since"] = state.value["last_modified"]
    r = client.get(url, headers=headers)
    if r.status_code == 304:
        return None
    r.raise_for_status()
    value = {k: v for k, v in {"etag": r.headers.get("etag"),
                               "last_modified": r.headers.get("last-modified")}.items() if v}
    stmt = insert(SystemState).values(key=_cache_key(source_id), value=value)
    db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": stmt.excluded.value}))
    return r
