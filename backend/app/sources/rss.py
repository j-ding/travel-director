"""RSS/Atom adapter. Parser chosen per source via `parser:` in sources.yaml
(flight_deal_title | deal_line | none)."""
from __future__ import annotations

import calendar
from datetime import datetime, timezone

import feedparser
from sqlalchemy.orm import Session

from app.models import Source
from app.sources.base import LeadIn, RawItemIn, SourceConfigError, SourceSkipped
from app.sources.http import conditional_get, http_client, robots_allows
from app.sources.parsers.deals import parse_deal_line, parse_flight_deal_title
from app.sources.text import html_to_text, sha256, truncate

MAX_ITEMS = 100


class FeedFormatError(Exception):
    pass


class RssAdapter:
    def __init__(self, source: Source):
        self.parser = (source.config or {}).get("parser", "none")

    def fetch(self, source: Source, db: Session) -> list[RawItemIn]:
        if not source.url:
            raise SourceConfigError("rss source has no url")
        with http_client() as client:
            if not robots_allows(client, source.url):
                raise SourceSkipped("robots.txt disallows this URL")
            r = conditional_get(client, db, source.id, source.url)
        if r is None:
            raise SourceSkipped("not modified")
        ctype = r.headers.get("content-type", "").lower()
        head = r.content[:512].lstrip().lower()
        if "html" in ctype and not head.startswith(b"<?xml") and b"<rss" not in head and b"<feed" not in head:
            raise FeedFormatError(
                "URL returned an HTML page, not a feed (often bot protection). "
                "Not bypassed by design: subscribe its newsletter to the Intelligence Inbox instead.")
        feed = feedparser.parse(r.content)
        if feed.bozo and not feed.entries:
            raise FeedFormatError(f"unparseable feed: {type(feed.bozo_exception).__name__}")
        items = []
        for e in feed.entries[:MAX_ITEMS]:
            summary, _ = html_to_text(e.get("summary", ""))
            title, _ = html_to_text(e.get("title", ""))
            published = None
            if e.get("published_parsed"):
                published = datetime.fromtimestamp(calendar.timegm(e.published_parsed), timezone.utc)
            items.append(RawItemIn(
                content_hash=sha256(e.get("id") or e.get("link"), title),
                title=truncate(title, 500), url=e.get("link"), excerpt=truncate(summary, 1500),
                published_at=published,
                payload={"categories": [t.get("term") for t in e.get("tags", [])][:10]},
            ))
        return items

    def parse(self, item: RawItemIn) -> list[LeadIn]:
        if self.parser == "flight_deal_title":
            return parse_flight_deal_title(item.title or "", item.url)
        if self.parser == "deal_line":
            return parse_deal_line(item.title or "", item.url)
        return []   # news feeds: stored as signals, no price leads
