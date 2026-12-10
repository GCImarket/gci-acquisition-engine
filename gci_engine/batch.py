"""Daily approval batch: new, verified cold prospects are composed into
draft first emails and wait for the owner's approval. Nothing reaches a new
person without an approved batch item."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from urllib.parse import urlencode

from .compose import ComposeError, compose, sign
from .store import Store, now_iso


def build_batch(store: Store, settings, today: str | None = None) -> dict:
    today = today or datetime.now(timezone.utc).date().isoformat()
    batch_id = f"b{today.replace('-', '')}"
    if store.conn.execute("SELECT 1 FROM batches WHERE id=?", (batch_id,)).fetchone():
        return {"batch_id": batch_id, "status": "exists", "items": _count(store, batch_id)}
    limit = settings["batch"]["max_new_prospects_per_batch"]
    enabled = [k for k in settings.enabled_divisions() if settings.division(k).get("outreach_mode") == "cold_b2b"]
    if not enabled:
        return {"batch_id": batch_id, "status": "no enabled cold divisions", "items": 0}
    qs = ",".join("?" for _ in enabled)
    candidates = store.prospects(
        f"status='verified' AND consent_basis='cold_b2b' AND division IN ({qs}) "
        "AND id NOT IN (SELECT prospect_id FROM batch_items)",
        tuple(enabled),
    )
    prio = {k: settings.division(k).get("priority", 99) for k in enabled}
    candidates = sorted(candidates, key=lambda p: (prio[p["division"]], -p["score"], p["id"]))
    items, skipped = [], {}
    for p in candidates:
        if len(items) >= limit:
            break
        if store.is_suppressed(p["email"]):
            continue
        try:
            msg = compose(p, p["division"], 1, settings)
        except ComposeError as exc:
            reason = str(exc)
            skipped[reason] = skipped.get(reason, 0) + 1
            if "website findings" in reason:
                facts = json.loads(p["site_facts"] or "{}")
                if facts and not facts.get("error"):  # checked and genuinely nothing to report
                    store.update_prospect(p["id"], status="rejected", verify_reason=reason)
                # unchecked or temporarily unreachable: stays verified and is retried
            continue
        items.append((p, msg))
    if not items:
        return {"batch_id": batch_id, "status": "empty", "items": 0, "skipped": skipped}
    with store.tx() as c:
        c.execute("INSERT INTO batches (id, created_at, status, item_count) VALUES (?,?,?,?)",
                  (batch_id, now_iso(), "pending", len(items)))
        for p, msg in items:
            c.execute(
                "INSERT INTO batch_items (batch_id, prospect_id, division, subject, body) VALUES (?,?,?,?,?)",
                (batch_id, p["id"], msg.division, msg.subject, msg.body),
            )
            c.execute("UPDATE prospects SET status='queued', updated_at=? WHERE id=?", (now_iso(), p["id"]))
    return {"batch_id": batch_id, "status": "created", "items": len(items), "skipped": skipped}


def _count(store: Store, batch_id: str) -> int:
    return store.conn.execute("SELECT COUNT(*) FROM batch_items WHERE batch_id=?", (batch_id,)).fetchone()[0]


def decision_link(settings, batch_id: str, target: str, decision: str) -> str:
    secret = settings.secret("GCI_SIGNING_SECRET") or "unset-signing-secret"
    base = (settings.get("public_base_url") or "https://example.invalid").rstrip("/")
    q = {"b": batch_id, "t": target, "d": decision, "s": sign(secret, "approve", batch_id, target, decision)}
    return f"{base}/approve?{urlencode(q)}"


def verify_decision(settings, batch_id: str, target: str, decision: str, sig: str) -> bool:
    import hmac as _h
    secret = settings.secret("GCI_SIGNING_SECRET") or "unset-signing-secret"
    return decision in ("approved", "rejected") and _h.compare_digest(sig, sign(secret, "approve", batch_id, target, decision))


def apply_decision(store: Store, batch_id: str, target: str, decision: str, max_age_days: int = 5) -> int:
    """target = prospect id or 'all' (all still-pending items). Returns items changed."""
    batch = store.conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if not batch:
        return 0
    created = datetime.fromisoformat(batch["created_at"])
    if (datetime.now(timezone.utc) - created).days > max_age_days:
        return 0  # stale approvals are ignored; the prospects return to the next batch
    if target == "all":
        rows = store.conn.execute(
            "SELECT prospect_id FROM batch_items WHERE batch_id=? AND decision='pending'", (batch_id,)
        ).fetchall()
        ids = [r[0] for r in rows]
    else:
        ids = [int(target)]
    changed = 0
    with store.tx() as c:
        for pid in ids:
            cur = c.execute(
                "UPDATE batch_items SET decision=?, decided_at=? WHERE batch_id=? AND prospect_id=? AND decision='pending'",
                (decision, now_iso(), batch_id, pid),
            )
            if cur.rowcount:
                changed += 1
                if decision == "approved":
                    c.execute("UPDATE prospects SET status='approved', sequence_step=0, next_due_at=?, updated_at=? WHERE id=?",
                              (now_iso(), now_iso(), pid))
                else:
                    c.execute("UPDATE prospects SET status='rejected', verify_reason='rejected by owner', updated_at=? WHERE id=?",
                              (now_iso(), pid))
        left = c.execute("SELECT COUNT(*) FROM batch_items WHERE batch_id=? AND decision='pending'", (batch_id,)).fetchone()[0]
        c.execute("UPDATE batches SET status=? WHERE id=?", ("decided" if left == 0 else "partly decided", batch_id))
    return changed


def digest(store: Store, settings, batch_id: str) -> tuple[str, str, str]:
    """(subject, text, html) for the owner's daily approval email."""
    items = store.conn.execute(
        "SELECT bi.*, p.first_name, p.last_name, p.title, p.company, p.email, p.score, p.segment_reason "
        "FROM batch_items bi JOIN prospects p ON p.id=bi.prospect_id WHERE bi.batch_id=? ORDER BY bi.division, p.score DESC",
        (batch_id,),
    ).fetchall()
    pending = [i for i in items if i["decision"] == "pending"]
    subject = f"[GCI] {len(pending)} outreach drafts to approve ({batch_id})"
    all_ok = decision_link(settings, batch_id, "all", "approved")
    all_no = decision_link(settings, batch_id, "all", "rejected")
    text = [subject, "", f"Approve all: {all_ok}", f"Reject all: {all_no}", ""]
    h = [f"<h2>{html.escape(subject)}</h2>",
         f"<p><a href='{html.escape(all_ok)}'>Approve all</a> &middot; <a href='{html.escape(all_no)}'>Reject all</a></p>"]
    for i in pending:
        ok = decision_link(settings, batch_id, str(i["prospect_id"]), "approved")
        no = decision_link(settings, batch_id, str(i["prospect_id"]), "rejected")
        who = f"{i['first_name']} {i['last_name']}, {i['title']} at {i['company']} <{i['email']}> [{i['division']}, fit {i['score']}]"
        text += ["-" * 60, who, f"Why: {i['segment_reason']}", f"Subject: {i['subject']}", "", i["body"], "",
                 f"Approve: {ok}", f"Reject: {no}", ""]
        h.append("<hr><p><b>" + html.escape(who) + "</b><br><small>" + html.escape(i["segment_reason"]) + "</small></p>"
                 f"<p><b>Subject:</b> {html.escape(i['subject'])}</p><pre style='white-space:pre-wrap;font-family:inherit'>"
                 + html.escape(i["body"]) + f"</pre><p><a href='{html.escape(ok)}'>Approve</a> &middot; "
                 f"<a href='{html.escape(no)}'>Reject</a></p>")
    return subject, "\n".join(text), "\n".join(h)
