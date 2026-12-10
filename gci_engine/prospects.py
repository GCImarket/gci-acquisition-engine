"""Prospect import, normalization, de-duplication, verification and
segmentation."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from urllib.parse import urlparse

from .store import Store, now_iso

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

# Common free/consumer mailbox domains: not business addresses, so never cold-emailed.
CONSUMER_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "comcast.net",
    "att.net", "sbcglobal.net", "verizon.net", "proton.me", "protonmail.com", "gmx.com",
}
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "trashmail.com",
    "yopmail.com", "sharklasers.com", "getnada.com", "dispostable.com",
}
# Addresses that reach a function rather than a person. Allowed for opted-in mail; not cold.
ROLE_LOCALPARTS = {
    "abuse", "admin", "billing", "compliance", "devnull", "dns", "ftp", "hostmaster",
    "noreply", "no-reply", "postmaster", "privacy", "root", "security", "spam", "webmaster",
    "unsubscribe", "donotreply", "do-not-reply",
}

# Apollo CSV export header variants -> internal field names.
HEADER_MAP = {
    "first name": "first_name", "first_name": "first_name",
    "last name": "last_name", "last_name": "last_name",
    "title": "title", "job title": "title",
    "company": "company", "company name": "company", "company name for emails": "company_alt", "organization name": "company",
    "email": "email", "work email": "email", "email address": "email",
    "email status": "email_status", "email_status": "email_status",
    "website": "website", "company website": "website", "organization website": "website",
    "industry": "industry",
    "city": "city", "state": "state", "country": "country",
    "company city": "company_city", "company state": "company_state", "company country": "company_country",
    "apollo contact id": "source_ref", "person id": "source_ref", "id": "source_ref",
    "division": "division",
}


def normalize_email(email: str) -> str:
    return (email or "").strip().strip("<>").lower()


def email_domain(email: str) -> str:
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def normalize_domain(website: str) -> str:
    w = (website or "").strip().lower()
    if not w:
        return ""
    if "://" not in w:
        w = "http://" + w
    host = urlparse(w).hostname or ""
    return host[4:] if host.startswith("www.") else host


def normalize_website(website: str) -> str:
    w = (website or "").strip()
    if not w:
        return ""
    if "://" not in w:
        w = "https://" + w
    return w


def read_csv_rows(path: str | Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        rows = []
        for raw in reader:
            row = {}
            for k, v in raw.items():
                if k is None:
                    continue
                mapped = HEADER_MAP.get(k.strip().lower())
                if mapped and v is not None:
                    row[mapped] = v.strip()
            if not row.get("company") and row.get("company_alt"):
                row["company"] = row["company_alt"]
            for f in ("city", "state", "country"):
                if not row.get(f) and row.get(f"company_{f}"):
                    row[f] = row[f"company_{f}"]
            rows.append(row)
        return rows


def upsert_prospect(store: Store, row: dict, source: str, consent_basis: str, division: str = "") -> tuple[str, int | None]:
    """Insert or merge one prospect. Returns (outcome, id) where outcome is
    'inserted', 'merged', 'duplicate', 'suppressed' or 'invalid'."""
    email = normalize_email(row.get("email", ""))
    if not email or not EMAIL_RE.match(email):
        return "invalid", None
    if store.is_suppressed(email):
        return "suppressed", None
    website = normalize_website(row.get("website", ""))
    domain = normalize_domain(website) or email_domain(email)
    existing = store.get_prospect_by_email(email) or store.find_by_name_domain(
        row.get("first_name", ""), row.get("last_name", ""), domain
    )
    rank = {"cold_b2b": 0, "opted_in": 1, "customer": 2}
    if existing:
        updates = {}
        for f in ("first_name", "last_name", "title", "company", "industry", "city", "state", "country"):
            if row.get(f) and not existing[f]:
                updates[f] = row[f]
        if website and not existing["website"]:
            updates["website"] = website
        if row.get("email_status") and row["email_status"] != existing["email_status"]:
            updates["email_status"] = row["email_status"]
        # A stronger relationship (opted in, customer) always wins; it never downgrades.
        if rank[consent_basis] > rank[existing["consent_basis"]]:
            updates["consent_basis"] = consent_basis
            updates["source"] = source
        if division and not existing["division"]:
            updates["division"] = division
        if updates:
            store.update_prospect(existing["id"], **updates)
            return "merged", existing["id"]
        return "duplicate", existing["id"]
    rec = {
        "email": email,
        "first_name": row.get("first_name", ""),
        "last_name": row.get("last_name", ""),
        "title": row.get("title", ""),
        "company": row.get("company", ""),
        "domain": domain,
        "website": website,
        "industry": row.get("industry", ""),
        "city": row.get("city", ""),
        "state": row.get("state", ""),
        "country": row.get("country", ""),
        "division": division or row.get("division", ""),
        "source": source,
        "source_ref": row.get("source_ref", ""),
        "consent_basis": consent_basis,
        "collected_at": now_iso(),
        "email_status": row.get("email_status", ""),
        "status": "customer" if consent_basis == "customer" else "new",
    }
    return "inserted", store.insert_prospect(rec)


def import_csv(store: Store, path: str | Path, source: str, consent_basis: str, division: str = "") -> dict:
    counts: dict[str, int] = {}
    for row in read_csv_rows(path):
        outcome, _ = upsert_prospect(store, row, source, consent_basis, division)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def verify_prospect(p, settings) -> tuple[str, str]:
    """Returns ('pass'|'fail', reason). Cold outreach needs every check;
    opted-in contacts only need a deliverable-looking address."""
    email = p["email"]
    if not EMAIL_RE.match(email):
        return "fail", "invalid email syntax"
    local, domain = email.split("@", 1)
    if domain in DISPOSABLE_DOMAINS:
        return "fail", "disposable domain"
    if local in ROLE_LOCALPARTS:
        return "fail", "system or role mailbox"
    if p["consent_basis"] != "cold_b2b":
        return "pass", "opted-in or customer contact"
    if domain in CONSUMER_DOMAINS:
        return "fail", "consumer mailbox, not a business address"
    if (p["email_status"] or "").strip().lower() != "verified":
        return "fail", f"email status is '{p['email_status'] or 'unknown'}', cold outreach needs 'verified'"
    allowed = {c.lower() for c in settings.get("cold_outreach_countries", [])}
    if (p["country"] or "").strip().lower() not in allowed:
        return "fail", f"country '{p['country'] or 'unknown'}' is outside cold-outreach scope (US only)"
    return "pass", "verified US business address"


def verify_all(store: Store, settings) -> dict:
    counts = {"pass": 0, "fail": 0}
    for p in store.prospects("verify_result='pending' AND status IN ('new','customer')"):
        result, reason = verify_prospect(p, settings)
        updates = {"verify_result": result, "verify_reason": reason}
        if p["status"] == "new":
            updates["status"] = "verified" if result == "pass" else "rejected"
        store.update_prospect(p["id"], **updates)
        counts[result] += 1
    return counts


def _matches(text: str, needles: list[str]) -> list[str]:
    t = (text or "").lower()
    return [n for n in needles if re.search(r"(?<![a-z])" + re.escape(n.lower()), t)]


def segment_prospect(p, settings) -> tuple[str, int, str]:
    """Pick the best division and a fit score (0-100). An explicit division
    (set by the saved search that found the prospect) is kept."""
    best = ("", 0, "no division matched")
    for key, div in settings.divisions.items():
        ind = _matches(f"{p['industry']} {p['company']}", div["match"].get("industries", []))
        tit = _matches(p["title"], div["match"].get("titles", []))
        score = 0
        if ind:
            score += 50
        if tit:
            score += 30
        if p["website"]:
            score += 10
        if (p["email_status"] or "").lower() == "verified":
            score += 10
        if p["division"] == key:
            score = max(score, 60) + 20
        if not (ind or tit or p["division"] == key):
            continue
        reason = f"industry match {ind}" if ind else ""
        if tit:
            reason = (reason + "; " if reason else "") + f"title match {tit}"
        if p["division"] == key:
            reason = (reason + "; " if reason else "") + "set by source search"
        if score > best[1] or (score == best[1] and div.get("priority", 99) < settings.divisions.get(best[0], {}).get("priority", 99)):
            best = (key, min(score, 100), reason)
    return best


def segment_all(store: Store, settings) -> dict:
    counts: dict[str, int] = {}
    for p in store.prospects("status IN ('verified','customer') AND segment_reason=''"):
        key, score, reason = segment_prospect(p, settings)
        store.update_prospect(p["id"], division=key, score=score, segment_reason=reason or "no division matched")
        counts[key or "unassigned"] = counts.get(key or "unassigned", 0) + 1
    return counts
