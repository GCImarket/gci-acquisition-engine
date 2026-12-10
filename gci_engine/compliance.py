"""Hard compliance gate. Every message passes `check_message` immediately
before sending; any violation blocks it. Live sending additionally requires
`live_sending_allowed` to return no blockers."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from .store import Store

BANNED_SUBJECT = re.compile(r"^\s*(re|fw|fwd)\s*:", re.I)
# Claims that must never appear unless documented; the engine blocks them outright.
BANNED_PHRASES = [
    "guarantee", "guaranteed", "risk-free", "act now", "limited time", "100%", "testimonial",
    "clients say", "customers say", "#1", "number one", "best in the", "make money fast", "no obligation",
]


def _parse(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def add_business_days(start: datetime, days: int) -> datetime:
    d = start
    added = 0
    while added < days:
        d += timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d


def business_days_between(a: datetime, b: datetime) -> int:
    if b <= a:
        return 0
    n, d = 0, a
    while d.date() < b.date():
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def authorization_blockers(settings) -> list[str]:
    """Owner authorization and setup that live outreach depends on."""
    a = settings.authorization
    b = []
    if not settings.live_outreach_env:
        b.append("LIVE_OUTREACH environment variable is not 'true'")
    if not a.get("live_outreach_authorized"):
        b.append("config/authorization.json: live_outreach_authorized is false")
    for f in ("authorized_by", "authorized_on", "sending_mailbox", "sending_domain"):
        if not a.get(f):
            b.append(f"config/authorization.json: {f} is empty")
    for f in ("dns_spf_verified", "dns_dkim_verified", "dns_dmarc_verified", "postal_address_confirmed", "templates_approved"):
        if not a.get(f):
            b.append(f"config/authorization.json: {f} is false")
    for f in ("sender_name", "sender_email", "postal_address", "public_base_url"):
        if not settings.get(f):
            b.append(f"settings: {f} is not set")
    if not settings.secret("GCI_SIGNING_SECRET"):
        b.append("GCI_SIGNING_SECRET is not set (needed for unsubscribe and approval links)")
    for f in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD"):
        if not settings.secret(f):
            b.append(f"{f} is not set")
    return b


def deliverability_blockers(store: Store, settings) -> list[str]:
    s = settings["sending"]
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    sent = store.conn.execute("SELECT COUNT(*) FROM sends WHERE mode='live' AND sent_at>=?", (since,)).fetchone()[0]
    if sent < s.get("min_sends_for_rate_checks", 20):
        return []
    bounces = store.conn.execute("SELECT COUNT(*) FROM replies WHERE category='bounce' AND received_at>=?", (since,)).fetchone()[0]
    complaints = store.conn.execute(
        "SELECT COUNT(*) FROM suppression WHERE reason='complaint' AND created_at>=?", (since,)
    ).fetchone()[0]
    out = []
    if bounces / sent > s["max_bounce_rate_7d"]:
        out.append(f"auto-pause: bounce rate {bounces}/{sent} over 7 days exceeds {s['max_bounce_rate_7d']:.0%}")
    if complaints / sent > s["max_complaint_rate_7d"]:
        out.append(f"auto-pause: complaint rate {complaints}/{sent} over 7 days exceeds {s['max_complaint_rate_7d']:.1%}")
    return out


def daily_cap(store: Store, settings, today: date | None = None) -> int:
    """Ramp: the cap rises weekly from the first live send."""
    s = settings["sending"]
    first = store.conn.execute("SELECT MIN(sent_at) FROM sends WHERE mode='live'").fetchone()[0]
    today = today or datetime.now(timezone.utc).date()
    ramp = s["ramp_per_day"]
    if not first:
        return min(ramp[0], s["max_per_day"])
    weeks = max(0, (today - _parse(first).date()).days // s.get("ramp_week_length_days", 7))
    return min(ramp[min(weeks, len(ramp) - 1)], s["max_per_day"])


def sent_today(store: Store, mode: str, today: date | None = None) -> int:
    today = today or datetime.now(timezone.utc).date()
    return store.conn.execute(
        "SELECT COUNT(*) FROM sends WHERE mode=? AND substr(sent_at,1,10)=?", (mode, today.isoformat())
    ).fetchone()[0]


def check_message(store: Store, settings, prospect, msg, now: datetime | None = None) -> list[str]:
    """Per-message checks; returns a list of violations (empty = allowed)."""
    now = now or datetime.now(timezone.utc)
    v = []
    s = settings["sending"]
    div = settings.divisions.get(msg.division, {})
    email = prospect["email"]
    if store.is_suppressed(email):
        v.append("recipient is on the suppression list")
    if prospect["status"] in ("suppressed", "replied", "rejected", "completed"):
        v.append(f"prospect status is '{prospect['status']}'")
    if not div.get("enabled"):
        v.append(f"division '{msg.division}' is disabled: {div.get('disabled_reason', '')}")
    if prospect["consent_basis"] == "cold_b2b":
        if div.get("outreach_mode") != "cold_b2b":
            v.append(f"division '{msg.division}' allows opted-in contacts only")
        if prospect["verify_result"] != "pass":
            v.append(f"recipient failed verification: {prospect['verify_reason']}")
        allowed = {c.lower() for c in settings.get("cold_outreach_countries", [])}
        if (prospect["country"] or "").strip().lower() not in allowed:
            v.append("cold outreach is limited to US businesses")
        approved = store.conn.execute(
            "SELECT 1 FROM batch_items WHERE prospect_id=? AND decision='approved'", (prospect["id"],)
        ).fetchone()
        if not approved:
            v.append("prospect has not been approved by the owner")
    window = div.get("campaign_window")
    if window and not (window["start"] <= now.date().isoformat() <= window["end"]):
        v.append(f"outside campaign window {window['start']} to {window['end']}")
    # Content checks
    if "TODO_SET_SALES_URL" in msg.body or "example.invalid" in msg.body:
        v.append("sales link or public base URL is not configured")
    if "[postal address required]" in msg.body or "[sender name]" in msg.body:
        v.append("footer is missing sender name or postal address")
    if "/unsubscribe?" not in msg.body or "List-Unsubscribe" not in msg.headers:
        v.append("unsubscribe link or List-Unsubscribe header missing")
    if BANNED_SUBJECT.match(msg.subject):
        v.append("subject line pretends to be a reply or forward")
    low = (msg.subject + " " + msg.body).lower()
    hits = [p for p in BANNED_PHRASES if p in low]
    if hits:
        v.append("unsupported claim language: " + ", ".join(hits))
    if re.search(r"\{[a-z0-9_]+\??\}", msg.subject + msg.body):
        v.append("unfilled template placeholder")
    # Frequency checks
    steps_sent = store.conn.execute(
        "SELECT COUNT(*), MAX(sent_at) FROM sends WHERE prospect_id=? AND status='sent'", (prospect["id"],)
    ).fetchone()
    if msg.step > s["max_steps"] or steps_sent[0] >= s["max_steps"]:
        v.append("maximum number of emails for this prospect reached")
    last = _parse(steps_sent[1]) if steps_sent[1] else None
    if last and business_days_between(last, now) < s["min_business_days_between_steps"]:
        v.append("too soon after the previous email")
    already = store.conn.execute(
        "SELECT 1 FROM sends WHERE prospect_id=? AND step=? AND status='sent'", (prospect["id"], msg.step)
    ).fetchone()
    if already:
        v.append(f"step {msg.step} was already sent")
    retire_cutoff = (now - timedelta(days=30 * s["retire_months_after_sequence"])).isoformat()
    finished_recent = store.conn.execute(
        "SELECT 1 FROM sends WHERE prospect_id=? AND step=? AND sent_at>=? AND status='sent'",
        (prospect["id"], s["max_steps"], retire_cutoff),
    ).fetchone()
    if finished_recent and msg.step == 1:
        v.append("prospect completed a sequence within the retirement period")
    return v
