"""Ingest events written by the webhook receiver (purchases, refunds,
opt-ins, approvals, unsubscribes) into the store and apply them."""

from __future__ import annotations

import json
from pathlib import Path

from . import batch as batch_mod
from .compose import sign
from .prospects import upsert_prospect
from .store import Store, now_iso
import hmac


def load_event_files(store: Store, events_dir: str | Path) -> int:
    root = Path(events_dir)
    if not root.exists():
        return 0
    added = 0
    for path in sorted(root.rglob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if store.add_event(rec.get("id") or path.stem, rec.get("type", "unknown"), rec.get("source", "unknown"), rec, rec.get("received_at")):
            added += 1
    return added


def attribute(store: Store, email: str, occurred_at: str) -> tuple[int | None, str, str, str]:
    """Match a purchase to a prospect and campaign by email. Returns
    (prospect_id, division, campaign, attribution)."""
    p = store.get_prospect_by_email(email)
    if not p:
        return None, "", "", "unattributed"
    send = store.conn.execute(
        "SELECT division, utm_campaign FROM sends WHERE prospect_id=? AND mode='live' AND status='sent' AND sent_at<=? "
        "ORDER BY sent_at DESC LIMIT 1", (p["id"], occurred_at),
    ).fetchone()
    if send:
        return p["id"], send["division"], send["utm_campaign"], "outreach_email"
    if p["consent_basis"] in ("opted_in", "customer"):
        return p["id"], p["division"], "", "existing_contact"
    return p["id"], p["division"], "", "prospect_no_send"


def process_events(store: Store, settings) -> dict:
    counts: dict[str, int] = {}
    secret = settings.secret("GCI_SIGNING_SECRET") or "unset-signing-secret"
    for ev in store.unprocessed_events():
        rec = json.loads(ev["payload"])
        t = ev["type"]
        outcome = t
        if t == "purchase":
            email = rec.get("email", "")
            if email:
                pid, div, camp, how = attribute(store, email, rec.get("occurred_at") or now_iso())
                div = div or rec.get("division", "")  # product-level hint (Stripe metadata, Payhip store)
                with store.tx() as c:
                    c.execute(
                        "INSERT OR IGNORE INTO purchases (id, source, email, product, amount_cents, currency, occurred_at, prospect_id, division, campaign, attribution) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (rec["id"], rec.get("source", ""), email, rec.get("product", ""), int(rec.get("amount_cents") or 0),
                         rec.get("currency", "usd"), rec.get("occurred_at") or now_iso(), pid, div, camp, how),
                    )
                # A buyer becomes a customer: any cold sequence stops immediately.
                upsert_prospect(store, {"email": email}, rec.get("source", "purchase"), "customer")
                p = store.get_prospect_by_email(email)
                if p and p["status"] != "suppressed":
                    store.update_prospect(p["id"], status="customer", next_due_at="")
        elif t == "refund":
            ref = rec.get("ref") or ""
            with store.tx() as c:
                cur = c.execute("UPDATE purchases SET refunded_cents=refunded_cents+? WHERE id=?",
                                (int(rec.get("amount_cents") or 0), ref if ":" in ref else f"stripe-pi:{ref}"))
                if not cur.rowcount:
                    c.execute("UPDATE purchases SET refunded_cents=refunded_cents+? WHERE id=(SELECT id FROM purchases WHERE email=? AND source=? ORDER BY occurred_at DESC LIMIT 1)",
                              (int(rec.get("amount_cents") or 0), rec.get("email", ""), rec.get("source", "")))
        elif t == "optin":
            outcome = "optin:" + upsert_prospect(store, rec, "systeme", "opted_in")[0]
        elif t == "unsubscribe":
            email = rec.get("email", "")
            if email and hmac.compare_digest(rec.get("sig", ""), sign(secret, "unsub", email)):
                store.suppress(email, "unsubscribe", "link")
            else:
                outcome = "unsubscribe:bad_signature"
        elif t == "approval":
            if batch_mod.verify_decision(settings, rec.get("batch_id", ""), rec.get("target", ""), rec.get("decision", ""), rec.get("sig", "")):
                n = batch_mod.apply_decision(store, rec["batch_id"], rec["target"], rec["decision"], settings["batch"]["max_age_days_for_approval"])
                outcome = f"approval:{n}"
            else:
                outcome = "approval:bad_signature"
        counts[outcome] = counts.get(outcome, 0) + 1
        store.mark_event(ev["id"])
    return counts
