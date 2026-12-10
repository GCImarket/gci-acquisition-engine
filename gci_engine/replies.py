"""Reply monitoring over IMAP: matches replies to prospects, stops their
sequence, records opt-outs and bounces in the suppression list, and flags
interested replies for the owner."""

from __future__ import annotations

import email
import hashlib
import imaplib
import re
from email.header import decode_header, make_header
from email.utils import parseaddr

from .store import Store, now_iso

OPT_OUT = re.compile(
    r"\b(unsubscribe|remove me|take me off|stop emailing|stop sending|do not (contact|email)|don't (contact|email)|"
    r"opt[ -]?out|not interested|no thanks|no thank you)\b|^\s*no\.?\s*$",
    re.I | re.M,
)
COMPLAINT = re.compile(r"\b(spam|reported|harass)", re.I)
OUT_OF_OFFICE = re.compile(r"\b(out of (the )?office|on vacation|away from (the )?office|auto(matic)?[- ]?reply|autoreply)\b", re.I)
INTERESTED = re.compile(
    r"\b(interested|tell me more|more info|more information|how much|pricing|call me|schedule|set up a time|sounds good|"
    r"yes|send (me )?(details|info)|let's talk|lets talk|what does it include|can you)\b",
    re.I,
)
BOUNCE_FROM = re.compile(r"(mailer-daemon|postmaster|mail delivery)", re.I)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError):
        return value


def body_text(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                payload = part.get_payload(decode=True) or b""
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        return ""
    payload = msg.get_payload(decode=True) or b""
    return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")


def strip_quoted(text: str) -> str:
    """Keep only the new part of a reply."""
    lines = []
    for line in text.splitlines():
        if line.startswith(">") or re.match(r"^On .+ wrote:$", line.strip()) or line.strip() == "--":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def classify(from_addr: str, subject: str, text: str) -> str:
    fresh = strip_quoted(text)
    if BOUNCE_FROM.search(from_addr) or re.search(r"(undeliverable|delivery status notification|returned mail|delivery has failed)", subject, re.I):
        return "bounce"
    if OUT_OF_OFFICE.search(subject) or OUT_OF_OFFICE.search(fresh[:500]):
        return "out_of_office"
    if COMPLAINT.search(fresh) and OPT_OUT.search(fresh):
        return "complaint"
    if OPT_OUT.search(fresh) or re.search(r"\bunsubscribe\b", subject, re.I):
        return "opt_out"
    if INTERESTED.search(fresh):
        return "interested"
    return "needs_review"


def bounced_recipient(msg: email.message.Message, text: str) -> str:
    for part in msg.walk():
        if part.get_content_type() == "message/delivery-status":
            for sub in part.get_payload():
                fr = sub.get("Final-Recipient") or sub.get("Original-Recipient")
                if fr:
                    return fr.split(";")[-1].strip().lower()
    m = re.search(r"[\w.%+'-]+@[\w.-]+\.[a-z]{2,}", text, re.I)
    return m.group(0).lower() if m else ""


def process_message(store: Store, raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    from_addr = parseaddr(msg.get("From", ""))[1].lower()
    subject = _decode(msg.get("Subject"))
    text = body_text(msg)
    category = classify(from_addr, subject, text)
    target = bounced_recipient(msg, text) if category == "bounce" else from_addr
    p = store.get_prospect_by_email(target) if target else None
    if p is None:
        # Mail that is not about a prospect is never stored. An unmatched opt-out
        # is still honored by adding only the address to the suppression list.
        if category in ("opt_out", "complaint") and target:
            store.suppress(target, category, "reply-unmatched")
        return {"category": "ignored", "prospect_id": None}
    rid = msg.get("Message-ID") or hashlib.sha256(raw).hexdigest()[:24]
    with store.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO replies (id, prospect_id, from_email, received_at, category, subject, snippet) VALUES (?,?,?,?,?,?,?)",
            (rid, p["id"] if p else None, target or from_addr, now_iso(), category, subject[:200], strip_quoted(text)[:500]),
        )
        if not cur.rowcount:
            return {"category": category, "duplicate": True}
    if category in ("opt_out", "complaint", "bounce"):
        store.suppress(p["email"], category, "reply")
    elif category in ("interested", "needs_review"):
        store.update_prospect(p["id"], status="replied", next_due_at="")
    # out_of_office: the sequence continues on its normal schedule
    return {"category": category, "prospect_id": p["id"]}


def poll_imap(store: Store, settings, mailbox: str = "INBOX", since_days: int = 14) -> dict:
    host = settings.secret("IMAP_HOST")
    user = settings.secret("IMAP_USERNAME") or settings.secret("SMTP_USERNAME")
    password = settings.secret("IMAP_PASSWORD") or settings.secret("SMTP_PASSWORD")
    if not (host and user and password):
        return {"status": "skipped", "reason": "IMAP_HOST / IMAP credentials not set"}
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")
    counts: dict[str, int] = {}
    conn = imaplib.IMAP4_SSL(host, int(settings.secret("IMAP_PORT") or 993))
    try:
        conn.login(user, password)
        conn.select(mailbox, readonly=True)
        typ, data = conn.search(None, "SINCE", since)
        for num in (data[0].split() if data and data[0] else []):
            typ, parts = conn.fetch(num, "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            res = process_message(store, parts[0][1])
            if not res.get("duplicate"):
                counts[res["category"]] = counts.get(res["category"], 0) + 1
    finally:
        try:
            conn.logout()
        except imaplib.IMAP4.error:
            pass
    return {"status": "ok", **counts}
