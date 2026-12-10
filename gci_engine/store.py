"""SQLite system of record for prospects, suppression, batches, sends,
replies, events and purchases."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS prospects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    first_name TEXT DEFAULT '',
    last_name TEXT DEFAULT '',
    title TEXT DEFAULT '',
    company TEXT DEFAULT '',
    domain TEXT DEFAULT '',
    website TEXT DEFAULT '',
    industry TEXT DEFAULT '',
    city TEXT DEFAULT '',
    state TEXT DEFAULT '',
    country TEXT DEFAULT '',
    division TEXT DEFAULT '',
    score INTEGER DEFAULT 0,
    source TEXT NOT NULL,
    source_ref TEXT DEFAULT '',
    consent_basis TEXT NOT NULL CHECK (consent_basis IN ('cold_b2b','opted_in','customer')),
    collected_at TEXT NOT NULL,
    email_status TEXT DEFAULT '',
    verify_result TEXT DEFAULT 'pending',
    verify_reason TEXT DEFAULT '',
    segment_reason TEXT DEFAULT '',
    site_facts TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    sequence_step INTEGER DEFAULT 0,
    last_contacted_at TEXT DEFAULT '',
    next_due_at TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prospects_status ON prospects(status);
CREATE INDEX IF NOT EXISTS idx_prospects_namekey ON prospects(first_name, last_name, domain);

CREATE TABLE IF NOT EXISTS suppression (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    item_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS batch_items (
    batch_id TEXT NOT NULL,
    prospect_id INTEGER NOT NULL,
    division TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending',
    decided_at TEXT DEFAULT '',
    PRIMARY KEY (batch_id, prospect_id)
);

CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prospect_id INTEGER NOT NULL,
    division TEXT NOT NULL,
    step INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('dry_run','live')),
    status TEXT NOT NULL DEFAULT 'sent',
    utm_campaign TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sends_prospect ON sends(prospect_id);

CREATE TABLE IF NOT EXISTS replies (
    id TEXT PRIMARY KEY,
    prospect_id INTEGER,
    from_email TEXT NOT NULL,
    received_at TEXT NOT NULL,
    category TEXT NOT NULL,
    subject TEXT DEFAULT '',
    snippet TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    processed INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS purchases (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    email TEXT NOT NULL,
    product TEXT DEFAULT '',
    amount_cents INTEGER DEFAULT 0,
    currency TEXT DEFAULT 'usd',
    occurred_at TEXT NOT NULL,
    refunded_cents INTEGER DEFAULT 0,
    prospect_id INTEGER,
    division TEXT DEFAULT '',
    campaign TEXT DEFAULT '',
    attribution TEXT DEFAULT 'unattributed'
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command TEXT NOT NULL,
    started_at TEXT NOT NULL,
    summary TEXT DEFAULT ''
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __del__(self):
        try:
            self.conn.close()
        except Exception:
            pass

    @contextmanager
    def tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ---------- prospects ----------
    def get_prospect_by_email(self, email: str):
        return self.conn.execute("SELECT * FROM prospects WHERE email = ?", (email,)).fetchone()

    def get_prospect(self, pid: int):
        return self.conn.execute("SELECT * FROM prospects WHERE id = ?", (pid,)).fetchone()

    def find_by_name_domain(self, first: str, last: str, domain: str):
        if not (first and last and domain):
            return None
        return self.conn.execute(
            "SELECT * FROM prospects WHERE lower(first_name)=? AND lower(last_name)=? AND domain=?",
            (first.lower(), last.lower(), domain),
        ).fetchone()

    def insert_prospect(self, rec: dict) -> int:
        ts = now_iso()
        rec = {**rec, "created_at": ts, "updated_at": ts}
        cols = ",".join(rec)
        qs = ",".join("?" for _ in rec)
        with self.tx() as c:
            cur = c.execute(f"INSERT INTO prospects ({cols}) VALUES ({qs})", tuple(rec.values()))
            return cur.lastrowid

    def update_prospect(self, pid: int, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        sets = ",".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE prospects SET {sets} WHERE id=?", (*fields.values(), pid))

    def prospects(self, where: str = "1=1", params: tuple = ()):
        return self.conn.execute(f"SELECT * FROM prospects WHERE {where} ORDER BY id", params).fetchall()

    # ---------- suppression ----------
    def suppress(self, email: str, reason: str, source: str) -> bool:
        email = email.strip().lower()
        if not email:
            return False
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO suppression (email, reason, source, created_at) VALUES (?,?,?,?)",
                (email, reason, source, now_iso()),
            )
            c.execute(
                "UPDATE prospects SET status='suppressed', next_due_at='', updated_at=? WHERE email=? AND status NOT IN ('customer')",
                (now_iso(), email),
            )
            return cur.rowcount > 0

    def is_suppressed(self, email: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM suppression WHERE email=?", (email.strip().lower(),)
        ).fetchone() is not None

    # ---------- events ----------
    def add_event(self, event_id: str, etype: str, source: str, payload: dict, received_at: str | None = None) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO events (id, type, source, received_at, payload) VALUES (?,?,?,?,?)",
                (event_id, etype, source, received_at or now_iso(), json.dumps(payload, sort_keys=True)),
            )
            return cur.rowcount > 0

    def unprocessed_events(self):
        return self.conn.execute("SELECT * FROM events WHERE processed=0 ORDER BY received_at, id").fetchall()

    def mark_event(self, event_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE events SET processed=1 WHERE id=?", (event_id,))

    # ---------- runs ----------
    def log_run(self, command: str, summary: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO runs (command, started_at, summary) VALUES (?,?,?)",
                (command, now_iso(), json.dumps(summary, sort_keys=True)),
            )
