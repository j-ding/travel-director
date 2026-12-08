"""Reddit (r/TravelDeals etc.) via the official OAuth API, application-only (read-only).

Needs a Reddit 'script' app: REDDIT_CLIENT_ID + REDDIT_CLIENT_SECRET. Follow Reddit's Data API
terms; this reads a few listings per hour for personal, non-commercial use. Posts are leads, not deals.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Source
from app.sources.base import LeadIn, RawItemIn, SourceConfigError
from app.sources.http import USER_AGENT, http_client
from app.sources.parsers.deals import parse_deal_line
from app.sources.text import clean_text, sha256, truncate

_token: dict = {}


def _get_token(client: httpx.Client, client_id: str, secret: str) -> str:
    if _token.get("value") and _token.get("expires", 0) > time.time() + 60:
        return _token["value"]
    r = client.post("https://www.reddit.com/api/v1/access_token", auth=(client_id, secret),
                    data={"grant_type": "client_credentials"}, headers={"User-Agent": USER_AGENT})
    if r.status_code in (401, 403):
        raise SourceConfigError("Reddit rejected the app credentials")
    r.raise_for_status()
    body = r.json()
    _token.update(value=body["access_token"], expires=time.time() + int(body.get("expires_in", 3600)))
    return _token["value"]


class RedditAdapter:
    def __init__(self, source: Source):
        self.subreddits = (source.config or {}).get("subreddits") or ["TravelDeals"]
        self.parse_subs = {s.lower() for s in ((source.config or {}).get("parse_subreddits") or ["TravelDeals"])}

    def fetch(self, source: Source, db: Session) -> list[RawItemIn]:
        s = get_settings()
        if not (s.reddit_client_id and s.reddit_client_secret):
            raise SourceConfigError("set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET in .env")
        items: list[RawItemIn] = []
        with http_client() as client:
            token = _get_token(client, s.reddit_client_id, s.reddit_client_secret.get_secret_value())
            for sub in self.subreddits:
                r = client.get(f"https://oauth.reddit.com/r/{sub}/new", params={"limit": 25, "raw_json": 1},
                               headers={"Authorization": f"bearer {token}", "User-Agent": USER_AGENT})
                r.raise_for_status()
                for child in r.json().get("data", {}).get("children", []):
                    d = child.get("data", {})
                    if d.get("stickied") or d.get("removed_by_category"):
                        continue
                    items.append(RawItemIn(
                        content_hash=sha256(d.get("name")),
                        title=truncate(clean_text(d.get("title", "")), 500),
                        url="https://www.reddit.com" + d.get("permalink", ""),
                        excerpt=truncate(clean_text(d.get("selftext", "")), 1500),
                        published_at=datetime.fromtimestamp(d["created_utc"], timezone.utc) if d.get("created_utc") else None,
                        payload={"subreddit": sub, "score": d.get("score"), "outbound_url": d.get("url")},
                    ))
        return items

    def parse(self, item: RawItemIn) -> list[LeadIn]:
        if str(item.payload.get("subreddit", "")).lower() not in self.parse_subs:
            return []   # e.g. r/awardtravel: mostly questions; kept as signals only
        leads = parse_deal_line(item.title or "", item.url)
        for lead in leads:
            lead.details["community_post"] = True
        return leads
