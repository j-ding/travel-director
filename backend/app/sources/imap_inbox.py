"""Travel Intelligence Inbox: a dedicated mailbox read over IMAP (SSL), read-only.

- Opens the folder read-only and uses BODY.PEEK, so it never marks, moves or deletes mail.
- Tracks UIDVALIDITY + last UID in system_state; first run looks back FIRST_RUN_DAYS only.
- Newsletter content is untrusted: stripped to plain text, truncated, never followed or obeyed.
"""
from __future__ import annotations

import email
import imaplib
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Source, SystemState
from app.sources.base import LeadIn, RawItemIn, SourceConfigError, SourceSkipped
from app.sources.parsers.deals import parse_text_block
from app.sources.text import clean_text, html_to_text, sha256, truncate

FIRST_RUN_DAYS = 7
MAX_MESSAGES = 50


def imap_connect(host: str, port: int) -> imaplib.IMAP4:
    """Tests monkeypatch this."""
    return imaplib.IMAP4_SSL(host, port, timeout=30)


def _body_text(msg: email.message.EmailMessage) -> tuple[str, list[str]]:
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        text = clean_text(part.get_content())
        if len(text) > 200:
            html_part = msg.get_body(preferencelist=("html",))
            links = html_to_text(html_part.get_content())[1] if html_part is not None else []
            return text, links
    part = msg.get_body(preferencelist=("html",))
    if part is not None:
        return html_to_text(part.get_content())
    return "", []


class ImapAdapter:
    def __init__(self, source: Source):
        self.config = source.config or {}

    def fetch(self, source: Source, db: Session) -> list[RawItemIn]:
        s = get_settings()
        if not (s.inbox_imap_host and s.inbox_imap_user and s.inbox_imap_password):
            raise SourceConfigError("set INBOX_IMAP_HOST, INBOX_IMAP_USER and INBOX_IMAP_PASSWORD in .env")
        folder = self.config.get("folder", "INBOX")
        state_key = f"imap_state:{source.id}"
        state_row = db.scalar(select(SystemState).where(SystemState.key == state_key))
        state = dict(state_row.value) if state_row else {}

        conn = imap_connect(s.inbox_imap_host, s.inbox_imap_port)
        try:
            conn.login(s.inbox_imap_user, s.inbox_imap_password.get_secret_value())
            typ, _ = conn.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                raise SourceConfigError(f"cannot open folder {folder!r}")
            uidvalidity = (conn.response("UIDVALIDITY")[1] or [b"0"])[0]
            uidvalidity = int(uidvalidity) if uidvalidity else 0
            if state.get("uidvalidity") != uidvalidity:
                state = {"uidvalidity": uidvalidity, "last_uid": 0}
            if state["last_uid"]:
                typ, data = conn.uid("SEARCH", None, f"UID {state['last_uid'] + 1}:*")
            else:
                since = (datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)).strftime("%d-%b-%Y")
                typ, data = conn.uid("SEARCH", None, f"SINCE {since}")
            uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > state["last_uid"])[:MAX_MESSAGES]
            items: list[RawItemIn] = []
            for uid in uids:
                typ, msg_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in msg_data if isinstance(p, tuple)), None)
                if typ != "OK" or raw is None:
                    continue
                items.append(self._to_item(raw, uid))
                state["last_uid"] = uid
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass

        stmt = insert(SystemState).values(key=state_key, value=state)
        db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": stmt.excluded.value}))
        if not items:
            raise SourceSkipped("no new messages")
        return items

    def _to_item(self, raw: bytes, uid: int) -> RawItemIn:
        msg = email.message_from_bytes(raw, policy=policy.default)
        sender = parseaddr(str(msg.get("From", "")))[1].lower()
        domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
        senders = self.config.get("senders") or {}
        publisher = next((name for dom, name in senders.items() if domain == dom or domain.endswith("." + dom)), domain)
        subject = clean_text(str(msg.get("Subject", "")))
        try:
            published = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
        except (TypeError, ValueError):
            published = None
        text, links = _body_text(msg)
        return RawItemIn(
            content_hash=sha256(str(msg.get("Message-ID") or ""), str(uid), subject),
            title=truncate(subject, 500), url=None, excerpt=truncate(text, 4000), published_at=published,
            payload={"publisher": publisher, "sender_domain": domain, "uid": uid,
                     "links": links[:20], "_body": truncate(text, 20000)},
        )

    def parse(self, item: RawItemIn) -> list[LeadIn]:
        body = item.payload.get("_body") or item.excerpt or ""
        leads = parse_text_block((item.title or "") + "\n" + body)
        for lead in leads:
            lead.details["publisher"] = item.payload.get("publisher")
        return leads
