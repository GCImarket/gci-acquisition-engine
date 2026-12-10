"""Sequencer and sender. Sends approved, due messages through SMTP when live
outreach is fully authorized; otherwise writes exact previews to the outbox
(dry run) without advancing any sequence."""

from __future__ import annotations

import smtplib
import ssl
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, formatdate
from pathlib import Path

from . import compliance
from .compose import ComposeError, compose
from .store import Store, now_iso


# Long header lines must not be RFC 2047-encoded: Gmail and Yahoo only honor a
# plain "<https://...>" List-Unsubscribe header for one-click unsubscribe.
MAIL_POLICY = policy.SMTP.clone(max_line_length=998)


def build_email(settings, msg) -> EmailMessage:
    em = EmailMessage(policy=MAIL_POLICY)
    em["From"] = formataddr((settings.get("sender_name") or "", settings.get("sender_email") or "noreply@example.invalid"))
    em["To"] = msg.to
    if settings.get("reply_to"):
        em["Reply-To"] = settings.get("reply_to")
    em["Subject"] = msg.subject
    em["Date"] = formatdate(localtime=False)
    domain = (settings.get("sender_email") or "@example.invalid").split("@")[-1]
    em["Message-ID"] = make_msgid(domain=domain)
    for k, v in msg.headers.items():
        em[k] = v
    em.set_content(msg.body)
    return em


class SmtpTransport:
    def __init__(self, settings):
        self.host = settings.secret("SMTP_HOST")
        self.port = int(settings.secret("SMTP_PORT") or 587)
        self.user = settings.secret("SMTP_USERNAME")
        self.password = settings.secret("SMTP_PASSWORD")
        self._conn = None

    def send(self, em: EmailMessage) -> None:
        if self._conn is None:
            ctx = ssl.create_default_context()
            if self.port == 465:
                self._conn = smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=30)
            else:
                self._conn = smtplib.SMTP(self.host, self.port, timeout=30)
                self._conn.starttls(context=ctx)
            self._conn.login(self.user, self.password)
        self._conn.send_message(em)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.quit()
            except smtplib.SMTPException:
                pass
            self._conn = None


def due_prospects(store: Store, now_s: str):
    return store.prospects(
        "status IN ('approved','in_sequence') AND next_due_at!='' AND next_due_at<=?", (now_s,)
    )


def run_send(store: Store, settings, outbox: str | Path, transport=None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    blockers = compliance.authorization_blockers(settings) + compliance.deliverability_blockers(store, settings)
    live = not blockers
    mode = "live" if live else "dry_run"
    outbox = Path(outbox) / now.date().isoformat()
    cap = compliance.daily_cap(store, settings, now.date())
    already = compliance.sent_today(store, "live", now.date()) if live else 0
    result = {"mode": mode, "blockers": blockers, "cap": cap, "sent": 0, "previewed": 0, "blocked": {}, "completed": 0}
    if live and transport is None:
        transport = SmtpTransport(settings)
    try:
        for p in due_prospects(store, now.isoformat()):
            if live and already + result["sent"] >= cap:
                result["blocked"]["daily cap reached"] = result["blocked"].get("daily cap reached", 0) + 1
                continue
            step = p["sequence_step"] + 1
            div = settings.divisions.get(p["division"], {})
            if step > len(div.get("sequence", [])):
                store.update_prospect(p["id"], status="completed", next_due_at="")
                result["completed"] += 1
                continue
            try:
                msg = compose(p, p["division"], step, settings)
            except ComposeError as exc:
                result["blocked"][str(exc)] = result["blocked"].get(str(exc), 0) + 1
                continue
            violations = compliance.check_message(store, settings, p, msg, now)
            if violations:
                for v in violations:
                    result["blocked"][v] = result["blocked"].get(v, 0) + 1
                continue
            em = build_email(settings, msg)
            if live:
                transport.send(em)
                with store.tx() as c:
                    c.execute(
                        "INSERT INTO sends (prospect_id, division, step, message_id, subject, sent_at, mode, status, utm_campaign) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (p["id"], msg.division, step, em["Message-ID"], msg.subject, now.isoformat(), "live", "sent", msg.utm_campaign),
                    )
                seq = div["sequence"]
                if step < len(seq):
                    nxt = compliance.add_business_days(now, max(seq[step]["delay_business_days"], settings["sending"]["min_business_days_between_steps"]))
                    store.update_prospect(p["id"], status="in_sequence", sequence_step=step, last_contacted_at=now.isoformat(), next_due_at=nxt.isoformat())
                else:
                    store.update_prospect(p["id"], status="completed", sequence_step=step, last_contacted_at=now.isoformat(), next_due_at="")
                result["sent"] += 1
            else:
                outbox.mkdir(parents=True, exist_ok=True)
                (outbox / f"{p['id']:06d}-step{step}.eml").write_bytes(bytes(em))
                result["previewed"] += 1
    finally:
        if live and hasattr(transport, "close"):
            transport.close()
    return result


def send_owner_email(settings, subject: str, text: str, html_body: str | None = None, transport=None) -> bool:
    """Internal notification to the owner (digest, report). Allowed while live
    outreach is disabled. Returns False when SMTP or owner_email is not set."""
    to = settings.get("owner_email")
    if not (to and settings.secret("SMTP_HOST") and settings.secret("SMTP_USERNAME")):
        return False
    em = EmailMessage()
    em["From"] = formataddr(("GCI Acquisition Engine", settings.get("sender_email") or settings.secret("SMTP_USERNAME")))
    em["To"] = to
    em["Subject"] = subject
    em["Date"] = formatdate(localtime=False)
    em.set_content(text)
    if html_body:
        em.add_alternative(html_body, subtype="html")
    transport = transport or SmtpTransport(settings)
    try:
        transport.send(em)
    finally:
        if hasattr(transport, "close"):
            transport.close()
    return True
