"""Test helpers. All people and companies in tests are synthetic and use
reserved example domains; they are test fixtures, never outreach data."""

from __future__ import annotations

import copy
import csv
import tempfile
from pathlib import Path

from gci_engine.config import load_settings
from gci_engine.store import Store

SECRET = "test-signing-secret"

BASE_ENV = {
    "GCI_SIGNING_SECRET": SECRET,
    "GCI_SALES_URL_AVR": "https://sales.example.com/avr",
    "GCI_SALES_URL_GBLC": "https://sales.example.com/gblc",
    "GCI_SALES_URL_PI": "https://sales.example.com/pi",
    "GCI_SALES_URL_RSA": "https://sales.example.com/rsa",
    "GCI_SENDER_NAME": "Test Sender",
    "GCI_SENDER_EMAIL": "sender@outreach.example.com",
    "GCI_POSTAL_ADDRESS": "100 Example Street, Example City, CA 90000",
    "GCI_PUBLIC_BASE_URL": "https://receiver.example.com",
    "GCI_OWNER_EMAIL": "owner@example.com",
}

LIVE_ENV = {**BASE_ENV, "LIVE_OUTREACH": "true", "SMTP_HOST": "smtp.example.com", "SMTP_USERNAME": "u", "SMTP_PASSWORD": "p"}

FULL_AUTH = {
    "live_outreach_authorized": True, "authorized_by": "Test Owner", "authorized_on": "2026-12-09",
    "sending_mailbox": "sender@outreach.example.com", "sending_domain": "outreach.example.com",
    "dns_spf_verified": True, "dns_dkim_verified": True, "dns_dmarc_verified": True,
    "postal_address_confirmed": True, "templates_approved": True, "divisions_authorized": ["avr", "gblc", "pi", "rsa"],
}


def settings(env=None, live=False):
    s = load_settings(dict(env or (LIVE_ENV if live else BASE_ENV)))
    s.divisions = copy.deepcopy(s.divisions)
    if live:
        s.authorization = dict(FULL_AUTH)
    return s


def store() -> Store:
    return Store(":memory:")


def write_csv(rows: list[dict]) -> Path:
    tmp = Path(tempfile.mkdtemp()) / "export.csv"
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return tmp


def apollo_row(first, last, email, company, title, industry, website, status="Verified", country="United States"):
    return {"First Name": first, "Last Name": last, "Title": title, "Company": company, "Email": email,
            "Email Status": status, "Website": website, "Industry": industry, "City": "Example City",
            "State": "California", "Country": country}


HTML_NO_SCHEMA = """<html><head><title>Example Chiropractic</title></head>
<body><h1>Welcome</h1><p>Care for the whole family.</p></body></html>"""

HTML_GOOD = """<html><head><title>Good Clinic</title><meta name="description" content="A clinic.">
<meta name="viewport" content="width=device-width">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"Chiropractor","name":"Good Clinic"}</script>
</head><body><h1>Good</h1></body></html>"""


def fake_fetch(pages: dict):
    """pages: url -> (status, body). Unknown URLs raise like an unreachable host."""
    import urllib.error

    def fetch(url, timeout, ua, max_bytes=2_000_000):
        if url in pages:
            status, body = pages[url]
            return status, body, url
        raise urllib.error.URLError("not found in fake")
    return fetch
