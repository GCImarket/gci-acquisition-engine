"""Command-line entry point: python -m gci_engine <command> [options]."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import batch as batch_mod
from . import compliance, events, prospects, replies, report, sender, sitecheck
from .config import load_settings
from .integrations.clients import ApiError, ApolloClient, SystemeClient, apollo_person_to_row, systeme_contact_to_row
from .store import Store


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def cmd_import_csv(st, s, a):
    return prospects.import_csv(st, a.path, a.source, a.consent, a.division or "")


def cmd_apollo_pull(st, s, a):
    key = s.secret("APOLLO_API_KEY")
    if not key:
        return {"status": "skipped", "reason": "APOLLO_API_KEY not set; import Apollo CSV exports with import-csv instead"}
    client = ApolloClient(key)
    searches = s.get("apollo", {}).get("saved_searches", {})
    out = {}
    budget = a.max_reveals
    for division, filters in searches.items():
        if not s.divisions.get(division, {}).get("enabled"):
            continue
        try:
            people = client.search_people(filters, per_page=min(25, budget or 25)).get("people") or []
        except ApiError as exc:
            out[division] = f"search failed: {exc}"
            continue
        counts = {}
        for person in people:
            row = apollo_person_to_row(person)
            if st.find_by_name_domain(row["first_name"], row["last_name"], prospects.normalize_domain(row["website"])):
                counts["already known"] = counts.get("already known", 0) + 1
                continue  # never spend a credit on someone already in the system
            if not row["email"] and budget > 0 and row["source_ref"]:
                try:
                    enriched = client.enrich(row["source_ref"]).get("person") or {}
                    row = apollo_person_to_row({**person, **enriched})
                    budget -= 1
                except ApiError as exc:
                    counts[f"enrich failed {exc.status}"] = counts.get(f"enrich failed {exc.status}", 0) + 1
                    continue
            outcome, _ = prospects.upsert_prospect(st, row, "apollo", "cold_b2b", division)
            counts[outcome] = counts.get(outcome, 0) + 1
        out[division] = counts
    return out


def cmd_systeme_pull(st, s, a):
    key = s.secret("SYSTEME_API_KEY")
    if not key:
        return {"status": "skipped", "reason": "SYSTEME_API_KEY not set"}
    counts = {}
    for c in SystemeClient(key).contacts():
        row = systeme_contact_to_row(c)
        if c.get("unsubscribed") or c.get("bounced"):
            st.suppress(row["email"], "systeme unsubscribed or bounced", "systeme")
            counts["suppressed"] = counts.get("suppressed", 0) + 1
            continue
        outcome, _ = prospects.upsert_prospect(st, row, "systeme", "opted_in")
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def cmd_systeme_tag(st, s, a):
    """Tag buyers in Systeme.io (buyer-<division>) so its own automations can
    follow up with opted-in customers; contacts that aren't in Systeme.io are skipped."""
    key = s.secret("SYSTEME_API_KEY")
    if not key:
        return {"status": "skipped", "reason": "SYSTEME_API_KEY not set"}
    client = SystemeClient(key)
    tags = client.tags()
    by_email = {c.get("email", "").lower(): c for c in client.contacts()}
    done = 0
    for p in st.conn.execute("SELECT DISTINCT email, division FROM purchases WHERE division!=''").fetchall():
        c = by_email.get(p["email"])
        if not c:
            continue
        name = f"buyer-{p['division']}"
        if name not in tags:
            tags[name] = client.create_tag(name)
        if name not in [t.get("name") for t in c.get("tags") or []]:
            client.add_tag(c["id"], tags[name])
            done += 1
    return {"tagged": done}


def cmd_ingest(st, s, a):
    added = events.load_event_files(st, Path(a.data) / "events")
    return {"new_events": added, "processed": events.process_events(st, s)}


def cmd_verify(st, s, a):
    return prospects.verify_all(st, s)


def cmd_segment(st, s, a):
    return prospects.segment_all(st, s)


def cmd_sitecheck(st, s, a):
    return sitecheck.check_all(st, s, limit=a.limit)


def _save(data_dir: str, sub: str, name: str, content: str) -> str:
    p = Path(data_dir) / sub / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return str(p)


def cmd_batch(st, s, a):
    res = batch_mod.build_batch(st, s)
    if res.get("items") and res["status"] == "created":
        subj, text, html_body = batch_mod.digest(st, s, res["batch_id"])
        res["saved"] = _save(a.data, "batches", f"{res['batch_id']}.html", html_body)
        try:
            res["emailed_owner"] = sender.send_owner_email(s, subj, text, html_body)
        except Exception as exc:  # the batch is still saved; report the email failure
            res["emailed_owner"] = f"failed: {exc}"
    return res


def cmd_approve(st, s, a):
    return {"changed": batch_mod.apply_decision(st, a.batch, a.target, a.decision, s["batch"]["max_age_days_for_approval"])}


def cmd_send(st, s, a):
    return sender.run_send(st, s, Path(a.data) / "outbox")


def cmd_replies(st, s, a):
    return replies.poll_imap(st, s)


def cmd_report(st, s, a):
    r = report.build_report(st, s, days=a.days)
    subj, text, html_body = report.render_report(r)
    r["saved"] = _save(a.data, "reports", f"{datetime.now(timezone.utc):%Y-%m-%d}.html", html_body)
    if a.email:
        try:
            r["emailed_owner"] = sender.send_owner_email(s, subj, text, html_body)
        except Exception as exc:
            r["emailed_owner"] = f"failed: {exc}"
    return r


def cmd_status(st, s, a):
    return {
        "live_outreach_blockers": compliance.authorization_blockers(s) + compliance.deliverability_blockers(st, s),
        "enabled_divisions": s.enabled_divisions(),
        "disabled_divisions": {k: v.get("disabled_reason", "") for k, v in s.divisions.items() if not v.get("enabled")},
        "unconfigured_sales_urls": [k for k, v in s.divisions.items() if "TODO_SET_SALES_URL" in v.get("sales_url", "")],
        "prospects_by_status": {r[0]: r[1] for r in st.conn.execute("SELECT status, COUNT(*) FROM prospects GROUP BY status")},
        "suppressed": st.conn.execute("SELECT COUNT(*) FROM suppression").fetchone()[0],
        "daily_cap": compliance.daily_cap(st, s),
    }


def cmd_suppress(st, s, a):
    return {"suppressed": st.suppress(a.email, a.reason, "owner"), "email": a.email.strip().lower()}


def cmd_import_dropped(st, s, a):
    """Import Apollo CSV exports dropped into DATA/imports/. A file named
    '<division>__anything.csv' (e.g. avr__la-clinics.csv) is tagged with that
    division. Imported files move to DATA/imports/done/."""
    root = Path(a.data) / "imports"
    if not root.exists():
        return {"files": 0}
    out = {}
    for f in sorted(root.glob("*.csv")):
        div = f.name.split("__", 1)[0] if "__" in f.name else ""
        div = div if div in s.divisions else ""
        out[f.name] = prospects.import_csv(st, f, "apollo_csv", "cold_b2b", div)
        done = root / "done"
        done.mkdir(exist_ok=True)
        f.rename(done / f.name)
    return out


def cmd_daily(st, s, a):
    """The nightly pipeline in one command."""
    out = {"ingest": cmd_ingest(st, s, a), "imports": cmd_import_dropped(st, s, a), "systeme_pull": cmd_systeme_pull(st, s, a), "apollo_pull": cmd_apollo_pull(st, s, a),
           "verify": cmd_verify(st, s, a), "segment": cmd_segment(st, s, a), "sitecheck": cmd_sitecheck(st, s, a)}
    out["batch"] = cmd_batch(st, s, a)
    return out


COMMANDS = {
    "import-csv": cmd_import_csv, "apollo-pull": cmd_apollo_pull, "systeme-pull": cmd_systeme_pull, "systeme-tag": cmd_systeme_tag,
    "ingest": cmd_ingest, "verify": cmd_verify, "segment": cmd_segment, "sitecheck": cmd_sitecheck, "batch": cmd_batch,
    "approve": cmd_approve, "send": cmd_send, "replies": cmd_replies, "report": cmd_report, "status": cmd_status, "daily": cmd_daily,
    "suppress": cmd_suppress, "import-dropped": cmd_import_dropped,
}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gci_engine", description="GCI customer acquisition engine")
    ap.add_argument("--data", default="data", help="data directory (private): database, events, outbox, reports")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        p = sub.add_parser(name)
        if name == "import-csv":
            p.add_argument("path")
            p.add_argument("--source", default="apollo_csv")
            p.add_argument("--consent", choices=["cold_b2b", "opted_in", "customer"], required=True)
            p.add_argument("--division", choices=["avr", "gblc", "pi", "rsa", "piai", "promo"])
        if name in ("apollo-pull", "daily"):
            p.add_argument("--max-reveals", type=int, default=25, help="cap on Apollo email reveals (credits) per run")
        if name in ("sitecheck", "daily"):
            p.add_argument("--limit", type=int, default=40)
        if name == "approve":
            p.add_argument("--batch", required=True)
            p.add_argument("--target", required=True, help="prospect id or 'all'")
            p.add_argument("--decision", choices=["approved", "rejected"], required=True)
        if name == "suppress":
            p.add_argument("email")
            p.add_argument("--reason", default="owner request")
        if name == "report":
            p.add_argument("--days", type=int, default=7)
            p.add_argument("--email", action="store_true")
    a = ap.parse_args(argv)
    s = load_settings()
    st = Store(Path(a.data) / "engine.sqlite")
    try:
        result = COMMANDS[a.command](st, s, a)
        st.log_run(a.command, result if isinstance(result, dict) else {"result": result})
        _print(result)
        return 0
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
