import hashlib
import hmac
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gci_engine.compose import sign
from gci_engine.integrations import webhooks as wh
from server import app

STRIPE_SECRET = "whsec_test"
PAYHIP_KEY = "payhip-test-key"
SECRET = "test-signing-secret"


def stripe_sig(payload: bytes, ts: int | None = None, secret: str = STRIPE_SECRET) -> str:
    ts = ts or int(time.time())
    return f"t={ts},v1=" + hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()


CHECKOUT = {"id": "evt_1", "type": "checkout.session.completed", "created": 1765300000,
            "data": {"object": {"payment_status": "paid", "amount_total": 29700, "currency": "usd",
                                "customer_details": {"email": "Buyer@Clinic.example.com"}, "metadata": {"division": "avr", "utm_campaign": "avr-local"}}}}
PAYHIP_PAID = {"id": "ph1", "email": "reader@school.example.com", "currency": "USD", "price": 2499, "type": "paid", "date": 1765300000,
               "items": [{"product_name": "Black Inventors Vol. I"}], "signature": hashlib.sha256(PAYHIP_KEY.encode()).hexdigest()}


class Normalizers(unittest.TestCase):
    def test_stripe_signature(self):
        body = json.dumps(CHECKOUT).encode()
        wh.verify_stripe(body, stripe_sig(body), STRIPE_SECRET)
        with self.assertRaises(wh.SignatureError):
            wh.verify_stripe(body, stripe_sig(body, secret="other"), STRIPE_SECRET)
        with self.assertRaises(wh.SignatureError):
            wh.verify_stripe(body, stripe_sig(body, ts=int(time.time()) - 3600), STRIPE_SECRET)
        with self.assertRaises(wh.SignatureError):
            wh.verify_stripe(body, "garbage", STRIPE_SECRET)

    def test_stripe_normalize(self):
        ev = wh.normalize_stripe(CHECKOUT)
        self.assertEqual((ev["type"], ev["email"], ev["amount_cents"], ev["product"]), ("purchase", "buyer@clinic.example.com", 29700, "avr"))
        unpaid = json.loads(json.dumps(CHECKOUT))
        unpaid["data"]["object"]["payment_status"] = "unpaid"
        self.assertIsNone(wh.normalize_stripe(unpaid))
        self.assertIsNone(wh.normalize_stripe({"type": "customer.created", "data": {"object": {}}}))

    def test_payhip(self):
        wh.verify_payhip(PAYHIP_PAID, PAYHIP_KEY)
        with self.assertRaises(wh.SignatureError):
            wh.verify_payhip({**PAYHIP_PAID, "signature": "bad"}, PAYHIP_KEY)
        ev = wh.normalize_payhip(PAYHIP_PAID)
        self.assertEqual((ev["id"], ev["amount_cents"], ev["product"]), ("payhip:ph1", 2499, "Black Inventors Vol. I"))
        ref = wh.normalize_payhip({**PAYHIP_PAID, "type": "refunded", "amount_refunded": 2499})
        self.assertEqual((ref["type"], ref["ref"]), ("refund", "payhip:ph1"))

    def test_systeme(self):
        sale = wh.normalize_systeme({"type": "SALE_NEW", "data": {"customer": {"email": "A@B.example.com"}, "order": {"amount": "1297.00"}}}, "x1")
        self.assertEqual((sale["type"], sale["email"], sale["amount_cents"]), ("purchase", "a@b.example.com", 129700))
        optin = wh.normalize_systeme({"type": "CONTACT_OPT_IN", "data": {"contact": {"email": "c@d.example.com", "firstName": "Cy"}}}, "x2")
        self.assertEqual((optin["type"], optin["first_name"]), ("optin", "Cy"))
        self.assertIsNone(wh.normalize_systeme({"type": "x"}, "x3"))


class Receiver(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        env = {"GCI_SIGNING_SECRET": SECRET, "STRIPE_WEBHOOK_SECRET": STRIPE_SECRET, "PAYHIP_API_KEY": PAYHIP_KEY,
               "SYSTEME_WEBHOOK_TOKEN": "tok123", "GCI_EVENTS_DIR": str(cls.tmp)}
        cls.srv = app.serve(port=0, env=env)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, path, data=None, headers=None, method=None):
        r = urllib.request.Request(self.base + path, data=data, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def events(self):
        return [json.loads(p.read_text()) for p in self.tmp.rglob("*.json")]

    def test_health(self):
        self.assertEqual(self.req("/health")[0], 200)

    def test_stripe_endpoint(self):
        body = json.dumps(CHECKOUT).encode()
        self.assertEqual(self.req("/webhooks/stripe", body, {"Stripe-Signature": "t=1,v1=bad"})[0], 400)
        code, _ = self.req("/webhooks/stripe", body, {"Stripe-Signature": stripe_sig(body), "Content-Type": "application/json"})
        self.assertEqual(code, 200)
        self.assertTrue(any(e["id"] == "stripe:evt_1" and e["received_at"] for e in self.events()))

    def test_payhip_and_systeme_endpoints(self):
        self.assertEqual(self.req("/webhooks/payhip", json.dumps(PAYHIP_PAID).encode())[0], 200)
        self.assertEqual(self.req("/webhooks/payhip", json.dumps({**PAYHIP_PAID, "signature": "x"}).encode())[0], 400)
        sale = json.dumps({"type": "SALE_NEW", "data": {"customer": {"email": "s@t.example.com"}, "amount": 697}}).encode()
        self.assertEqual(self.req("/webhooks/systeme?token=wrong", sale)[0], 400)
        self.assertEqual(self.req("/webhooks/systeme?token=tok123", sale)[0], 200)
        ids = [e["id"] for e in self.events()]
        self.assertIn("payhip:ph1", ids)
        self.assertTrue(any(i.startswith("systeme:") for i in ids))

    def test_approval_requires_post_and_signature(self):
        q = f"b=b20261214&t=all&d=approved&s={sign(SECRET, 'approve', 'b20261214', 'all', 'approved')}"
        code, body = self.req("/approve?" + q)
        self.assertEqual(code, 200)
        self.assertIn("<form method='post'", body)
        self.assertFalse(any(e["type"] == "approval" for e in self.events()))  # a GET (link scanner) records nothing
        self.assertEqual(self.req("/approve", q.encode(), method="POST")[0], 200)
        self.assertTrue(any(e["type"] == "approval" and e["target"] == "all" for e in self.events()))
        self.assertEqual(self.req("/approve", q.replace("approved&s", "rejected&s").encode(), method="POST")[0], 403)

    def test_unsubscribe_one_click(self):
        e = "ada@clinic.example.com"
        q = f"e=ada%40clinic.example.com&s={sign(SECRET, 'unsub', e)}"
        self.assertEqual(self.req("/unsubscribe?" + q)[0], 200)
        self.assertEqual(self.req("/unsubscribe?" + q, b"List-Unsubscribe=One-Click", method="POST")[0], 200)
        self.assertTrue(any(ev["type"] == "unsubscribe" and ev["email"] == e for ev in self.events()))
        self.assertEqual(self.req("/unsubscribe?e=x%40y.example.com&s=bad", b"", method="POST")[0], 403)


if __name__ == "__main__":
    unittest.main()
