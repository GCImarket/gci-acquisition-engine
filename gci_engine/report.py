"""Weekly results report: sends, replies, opt-outs, purchases and revenue by
division and campaign. Counts only what was measured."""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

from .store import Store


def _pct(n: int, d: int) -> str:
    return f"{(100 * n / d):.1f}%" if d else "n/a (no sends)"


def build_report(store: Store, settings, days: int = 7, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()
    q = store.conn.execute
    sends = q("SELECT division, COUNT(*) n FROM sends WHERE mode='live' AND status='sent' AND sent_at>=? GROUP BY division", (since,)).fetchall()
    sent_by = {r["division"]: r["n"] for r in sends}
    rep = q("SELECT p.division, r.category, COUNT(*) n FROM replies r LEFT JOIN prospects p ON p.id=r.prospect_id "
            "WHERE r.received_at>=? GROUP BY p.division, r.category", (since,)).fetchall()
    replies: dict[str, dict] = {}
    for r in rep:
        replies.setdefault(r["division"] or "unmatched", {})[r["category"]] = r["n"]
    pur = q("SELECT division, campaign, attribution, COUNT(*) n, SUM(amount_cents-refunded_cents) net FROM purchases "
            "WHERE occurred_at>=? GROUP BY division, campaign, attribution", (since,)).fetchall()
    divisions = {}
    for key, div in sorted(settings.divisions.items(), key=lambda kv: kv[1].get("priority", 99)):
        s = sent_by.get(key, 0)
        r = replies.get(key, {})
        buys = [x for x in pur if x["division"] == key]
        matched = sum(x["n"] for x in buys if x["attribution"] == "outreach_email")
        divisions[key] = {
            "name": div["name"], "enabled": div.get("enabled", False), "sent": s,
            "replies": sum(r.values()) - r.get("bounce", 0) - r.get("out_of_office", 0),
            "interested": r.get("interested", 0), "opt_outs": r.get("opt_out", 0) + r.get("complaint", 0),
            "bounces": r.get("bounce", 0), "purchases": sum(x["n"] for x in buys),
            "purchases_from_outreach": matched, "net_revenue_cents": sum(x["net"] or 0 for x in buys),
            "reply_rate": _pct(sum(r.values()) - r.get("bounce", 0) - r.get("out_of_office", 0), s),
            "conversion_rate": _pct(matched, s),
        }
    unattributed = sum(x["n"] for x in pur if not x["division"])
    pipeline = {r["status"]: r["n"] for r in q("SELECT status, COUNT(*) n FROM prospects GROUP BY status").fetchall()}
    suppressed = q("SELECT COUNT(*) FROM suppression").fetchone()[0]
    return {"period_days": days, "generated_at": now.replace(microsecond=0).isoformat(), "divisions": divisions,
            "unattributed_purchases": unattributed, "pipeline": pipeline, "suppressed_total": suppressed,
            "total_net_revenue_cents": sum(d["net_revenue_cents"] for d in divisions.values()) +
            sum((x["net"] or 0) for x in pur if not x["division"])}


def render_report(r: dict) -> tuple[str, str, str]:
    subject = f"[GCI] Weekly acquisition report: ${r['total_net_revenue_cents'] / 100:,.2f} net revenue, last {r['period_days']} days"
    head = ["Division", "Sent", "Replies", "Interested", "Opt-outs", "Bounces", "Purchases", "From outreach", "Net revenue", "Reply rate", "Conversion"]
    rows = []
    for d in r["divisions"].values():
        rows.append([d["name"] + ("" if d["enabled"] else " (disabled)"), d["sent"], d["replies"], d["interested"], d["opt_outs"],
                     d["bounces"], d["purchases"], d["purchases_from_outreach"], f"${d['net_revenue_cents'] / 100:,.2f}",
                     d["reply_rate"], d["conversion_rate"]])
    text = [subject, "", " | ".join(head)] + [" | ".join(str(c) for c in row) for row in rows]
    text += ["", f"Unattributed purchases: {r['unattributed_purchases']}",
             "Pipeline: " + ", ".join(f"{k} {v}" for k, v in sorted(r["pipeline"].items())),
             f"Suppression list size: {r['suppressed_total']}",
             "Open rates are not reported: privacy features make them unreliable."]
    h = [f"<h2>{html.escape(subject)}</h2><table border='1' cellpadding='4' cellspacing='0'><tr>"
         + "".join(f"<th>{html.escape(c)}</th>" for c in head) + "</tr>"]
    for row in rows:
        h.append("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>")
    h.append("</table>" + "".join(f"<p>{html.escape(line)}</p>" for line in text[len(rows) + 4:]))
    return subject, "\n".join(text), "\n".join(h)
