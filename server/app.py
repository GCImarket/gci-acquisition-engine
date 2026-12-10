"""Webhook receiver for a free Render web service (standard library only).

Endpoints
  GET  /health
  POST /webhooks/stripe              Stripe-Signature verified
  POST /webhooks/payhip              Payhip signature verified
  POST /webhooks/systeme?token=...   shared secret in the URL
  GET  /approve?b=&t=&d=&s=          confirmation page (link scanners can't approve)
  POST /approve                      records a signed approval decision
  GET  /unsubscribe?e=&s=            confirmation page
  POST /unsubscribe?e=&s=            one-click unsubscribe (RFC 8058) or form

The receiver keeps no state: every accepted event is written as one JSON file
to the private data repository (or a local folder in development). The
scheduled pipeline ingests those files.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gci_engine.compose import sign  # noqa: E402
from gci_engine.integrations import webhooks as wh  # noqa: E402
from gci_engine.integrations.clients import GitHubEventSink, LocalEventSink  # noqa: E402

MAX_BODY = 1_000_000


def make_sink(env=os.environ):
    token = env.get("GITHUB_DATA_TOKEN", "")
    repo = env.get("GCI_DATA_REPO", "")
    if token and repo:
        return GitHubEventSink(repo, token, env.get("GCI_DATA_BRANCH", "main"))
    return LocalEventSink(env.get("GCI_EVENTS_DIR", "data"))


def event_path(event_id: str) -> str:
    now = datetime.now(timezone.utc)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", event_id)[:120]
    return f"events/{now:%Y/%m/%d}/{safe}.json"


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            f"<title>{html.escape(title)}</title></head><body style='font-family:system-ui;max-width:560px;margin:40px auto;padding:0 16px'>"
            f"<h2>{html.escape(title)}</h2>{body}</body></html>").encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "gci-receiver/1.0"
    env = os.environ
    sink = None

    # --- helpers ---
    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def _store(self, record: dict) -> None:
        record = {**record, "received_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
        self.sink.write(event_path(record["id"]), record)

    def _secret(self) -> str:
        return self.env.get("GCI_SIGNING_SECRET", "")

    def log_message(self, fmt, *args):  # keep logs free of personal data (no query strings)
        sys.stderr.write("%s %s\n" % (self.command, urlparse(self.path).path))

    # --- routes ---
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/health"):
            return self._json(200, {"status": "ok", "service": "gci-acquisition-receiver"})
        if u.path == "/approve":
            if not self._valid_decision(q):
                return self._send(403, page("Link not valid", "<p>This approval link is invalid or incomplete.</p>"), "text/html; charset=utf-8")
            what = "all pending drafts in this batch" if q["t"] == "all" else f"draft #{html.escape(q['t'])}"
            verb = "Approve" if q["d"] == "approved" else "Reject"
            form = "".join(f"<input type='hidden' name='{k}' value='{html.escape(q[k])}'>" for k in ("b", "t", "d", "s"))
            return self._send(200, page(f"{verb} {what}?", f"<p>Batch {html.escape(q['b'])}.</p><form method='post' action='/approve'>{form}"
                                          f"<button type='submit' style='font-size:18px;padding:10px 20px'>{verb}</button></form>"), "text/html; charset=utf-8")
        if u.path == "/unsubscribe":
            if not self._valid_unsub(q):
                return self._send(403, page("Link not valid", "<p>This unsubscribe link is invalid.</p>"), "text/html; charset=utf-8")
            return self._send(200, page("Unsubscribe", f"<p>Stop all emails from GCI Marketing Group to {html.escape(q['e'])}?</p>"
                                         f"<form method='post'><button type='submit' style='font-size:18px;padding:10px 20px'>Unsubscribe</button></form>"),
                              "text/html; charset=utf-8")
        return self._send(404, b"not found")

    def do_POST(self):
        u = urlparse(self.path)
        try:
            body = self._body()
        except ValueError:
            return self._send(413, b"too large")
        try:
            if u.path == "/webhooks/stripe":
                return self._stripe(body)
            if u.path == "/webhooks/payhip":
                return self._payhip(body)
            if u.path == "/webhooks/systeme":
                return self._systeme(body, {k: v[0] for k, v in parse_qs(u.query).items()})
            if u.path == "/approve":
                return self._approve({k: v[0] for k, v in parse_qs(body.decode(errors="replace")).items()})
            if u.path == "/unsubscribe":
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if not self._valid_unsub(q):
                    return self._send(403, b"invalid link")
                self._store({"id": "unsub:" + hashlib.sha256(q["e"].encode()).hexdigest()[:24], "type": "unsubscribe",
                             "source": "link", "email": q["e"], "sig": q["s"]})
                return self._send(200, page("You're unsubscribed", "<p>You won't receive further emails from GCI Marketing Group.</p>"), "text/html; charset=utf-8")
        except wh.SignatureError as exc:
            return self._json(400, {"error": f"signature: {exc}"})
        except Exception as exc:  # return 500 so the sender retries later
            sys.stderr.write(f"error {type(exc).__name__}: {exc}\n")
            return self._json(500, {"error": "temporary failure"})
        return self._send(404, b"not found")

    # --- handlers ---
    def _stripe(self, body: bytes):
        wh.verify_stripe(body, self.headers.get("Stripe-Signature", ""), self.env.get("STRIPE_WEBHOOK_SECRET", ""))
        ev = wh.normalize_stripe(json.loads(body))
        if ev:
            self._store(ev)
        return self._json(200, {"received": True, "stored": bool(ev)})

    def _payhip(self, body: bytes):
        data = json.loads(body)
        wh.verify_payhip(data, self.env.get("PAYHIP_API_KEY", ""))
        ev = wh.normalize_payhip(data)
        if ev:
            self._store(ev)
        return self._json(200, {"received": True, "stored": bool(ev)})

    def _systeme(self, body: bytes, q: dict):
        token = self.env.get("SYSTEME_WEBHOOK_TOKEN", "")
        if not token or not hmac.compare_digest(q.get("token", ""), token):
            raise wh.SignatureError("bad token")
        data = json.loads(body)
        eid = hashlib.sha256(body).hexdigest()[:24]
        ev = wh.normalize_systeme(data, eid)
        if ev:
            self._store(ev)
        return self._json(200, {"received": True, "stored": bool(ev)})

    def _valid_decision(self, q: dict) -> bool:
        if not all(q.get(k) for k in ("b", "t", "d", "s")) or not self._secret():
            return False
        return q["d"] in ("approved", "rejected") and hmac.compare_digest(q["s"], sign(self._secret(), "approve", q["b"], q["t"], q["d"]))

    def _valid_unsub(self, q: dict) -> bool:
        if not (q.get("e") and q.get("s") and self._secret()):
            return False
        return hmac.compare_digest(q["s"], sign(self._secret(), "unsub", q["e"]))

    def _approve(self, q: dict):
        if not self._valid_decision(q):
            return self._send(403, page("Not recorded", "<p>The approval link is invalid.</p>"), "text/html; charset=utf-8")
        self._store({"id": f"approval:{q['b']}:{q['t']}:{q['d']}", "type": "approval", "source": "owner",
                     "batch_id": q["b"], "target": q["t"], "decision": q["d"], "sig": q["s"]})
        word = "approved" if q["d"] == "approved" else "rejected"
        return self._send(200, page("Recorded", f"<p>Marked as {word}. Approved emails go out at the next scheduled send.</p>"), "text/html; charset=utf-8")


def serve(port: int | None = None, env=None):
    env = env or os.environ
    Handler.env = env
    Handler.sink = make_sink(env)
    port = port or int(env.get("PORT", "10000"))
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    return httpd


if __name__ == "__main__":
    srv = serve()
    print(f"listening on {srv.server_address[1]}", flush=True)
    srv.serve_forever()
