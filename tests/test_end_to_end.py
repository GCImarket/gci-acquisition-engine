"""Full flow on synthetic data: import -> verify -> segment -> site check ->
approval batch -> signed approval -> dry run -> live send (fake SMTP) ->
follow-up timing -> reply handling -> purchase attribution -> report."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from pathlib import Path

from gci_engine import batch, compliance, events, prospects, replies, report, sender, sitecheck
from gci_engine.compose import sign
from tests import helpers as h


class FakeTransport:
    def __init__(self):
        self.sent = []

    def send(self, em):
        self.sent.append(em)

    def close(self):
        pass


def seed(st, s):
    path = h.write_csv([
        h.apollo_row("Ada", "Lane", "ada@clinic-one.example.com", "Clinic One Chiropractic", "Owner", "Chiropractic", "clinic-one.example.com"),
        h.apollo_row("Ben", "Ford", "ben@lawfirm.example.com", "Ford Law", "Managing Partner", "Law Practice", "lawfirm.example.com"),
        h.apollo_row("Cy", "Moss", "cy@goodclinic.example.com", "Good Clinic", "Owner", "Chiropractic", "goodclinic.example.com"),
        h.apollo_row("Di", "Park", "di@gmail.com", "Solo", "Owner", "Law Practice", "solo.example.com"),
        h.apollo_row("Ed", "Hale", "ed@north.example.com", "North Ltd", "Owner", "Law Practice", "north.example.com", country="Canada"),
        h.apollo_row("Fay", "Ruiz", "fay@library.example.com", "Example Public Library", "Library Director", "Libraries", "library.example.com"),
    ])
    prospects.import_csv(st, path, "apollo_csv", "cold_b2b")
    prospects.verify_all(st, s)
    prospects.segment_all(st, s)
    fetch = h.fake_fetch({
        "https://clinic-one.example.com": (200, h.HTML_NO_SCHEMA),
        "https://lawfirm.example.com": (200, h.HTML_NO_SCHEMA),
        "https://goodclinic.example.com": (200, h.HTML_GOOD),
        "https://goodclinic.example.com/robots.txt": (200, "Sitemap: https://goodclinic.example.com/sitemap.xml"),
    })
    sitecheck.check_all(st, s, fetch=fetch)


class EndToEnd(unittest.TestCase):
    def test_full_flow(self):
        st, s = h.store(), h.settings()
        seed(st, s)
        status = {r["email"]: r["status"] for r in st.prospects()}
        self.assertEqual(status["di@gmail.com"], "rejected")
        self.assertEqual(status["ed@north.example.com"], "rejected")

        res = batch.build_batch(st, s, today="2026-12-14")
        # Good Clinic has no website issues, so it gets no generic pitch.
        self.assertEqual(res["items"], 3, res)
        self.assertEqual(st.get_prospect_by_email("cy@goodclinic.example.com")["status"], "rejected")
        self.assertEqual(batch.build_batch(st, s, today="2026-12-14")["status"], "exists")
        subj, text, html = batch.digest(st, s, res["batch_id"])
        self.assertIn("3 outreach drafts to approve", subj)
        self.assertIn("/approve?b=b20261214&t=all&d=approved", text)

        # Owner rejects the library contact, approves the rest via a signed 'all' approval event.
        lib = st.get_prospect_by_email("fay@library.example.com")
        batch.apply_decision(st, res["batch_id"], str(lib["id"]), "rejected")
        st.add_event("approval:1", "approval", "owner", {"batch_id": res["batch_id"], "target": "all", "decision": "approved",
                                                         "sig": sign(h.SECRET, "approve", res["batch_id"], "all", "approved")})
        st.add_event("approval:forged", "approval", "owner", {"batch_id": res["batch_id"], "target": "all", "decision": "approved", "sig": "forged"})
        out = events.process_events(st, s)
        self.assertEqual(out, {"approval:2": 1, "approval:bad_signature": 1})

        # Dry run: previews written, nothing advanced.
        outbox = Path(tempfile.mkdtemp())
        mon = datetime(2026, 12, 14, 17, tzinfo=timezone.utc)
        dry = sender.run_send(st, s, outbox, now=mon)
        self.assertEqual((dry["mode"], dry["previewed"], dry["sent"]), ("dry_run", 2, 0))
        eml = message_from_bytes(next(outbox.rglob("*.eml")).read_bytes())
        self.assertIn("List-Unsubscribe-Post", eml)
        self.assertTrue(eml["List-Unsubscribe"].startswith("<https://receiver.example.com/unsubscribe?e="), eml["List-Unsubscribe"])
        self.assertNotIn("=?utf-8?", next(outbox.rglob("*.eml")).read_text())
        self.assertEqual(st.get_prospect_by_email("ada@clinic-one.example.com")["sequence_step"], 0)

        # Live (fully authorized settings, fake SMTP)
        live = h.settings(live=True)
        t = FakeTransport()
        r1 = sender.run_send(st, live, outbox, transport=t, now=mon)
        self.assertEqual((r1["mode"], r1["sent"]), ("live", 2), r1)
        ada = st.get_prospect_by_email("ada@clinic-one.example.com")
        self.assertEqual((ada["status"], ada["sequence_step"]), ("in_sequence", 1))
        self.assertEqual(datetime.fromisoformat(ada["next_due_at"]).date().isoformat(), "2026-12-17")  # +3 business days
        self.assertEqual(sender.run_send(st, live, outbox, transport=t, now=mon + timedelta(hours=1))["sent"], 0)  # nothing due

        # Ben replies "not interested" -> suppressed; Ada replies with interest -> sequence stops, owner follows up.
        raw_ben = b"From: Ben Ford <ben@lawfirm.example.com>\r\nSubject: Re: A quick AI visibility note\r\nMessage-ID: <r1@x>\r\n\r\nNo thanks, not interested.\r\n\r\nOn Mon wrote:\r\n> quoted\r\n"
        raw_ada = b"From: ada@clinic-one.example.com\r\nSubject: Re: note\r\nMessage-ID: <r2@x>\r\n\r\nInteresting - how much is the review and what does it include?\r\n"
        self.assertEqual(replies.process_message(st, raw_ben)["category"], "opt_out")
        self.assertEqual(replies.process_message(st, raw_ada)["category"], "interested")
        self.assertEqual(replies.process_message(st, raw_ada).get("duplicate"), True)
        self.assertTrue(st.is_suppressed("ben@lawfirm.example.com"))
        thu = datetime(2026, 12, 17, 17, tzinfo=timezone.utc)
        self.assertEqual(sender.run_send(st, live, outbox, transport=t, now=thu)["sent"], 0)

        # Ada buys through Stripe; the sale is matched to the outreach campaign.
        st.add_event("stripe:evt_9", "purchase", "stripe", {"id": "stripe:evt_9", "source": "stripe", "type": "purchase",
                                                             "email": "ada@clinic-one.example.com", "product": "avr", "amount_cents": 29700,
                                                             "currency": "usd", "occurred_at": (mon + timedelta(days=2)).isoformat()})
        st.add_event("payhip:z", "purchase", "payhip", {"id": "payhip:z", "source": "payhip", "type": "purchase", "email": "stranger@example.org", "division": "gblc",
                                                         "product": "book", "amount_cents": 2499, "occurred_at": mon.isoformat()})
        events.process_events(st, s)
        buy = st.conn.execute("SELECT * FROM purchases WHERE id='stripe:evt_9'").fetchone()
        self.assertEqual((buy["attribution"], buy["division"], buy["campaign"]), ("outreach_email", "avr", "avr-local"))
        self.assertEqual(st.get_prospect_by_email("ada@clinic-one.example.com")["status"], "customer")

        r = report.build_report(st, s, days=30, now=mon + timedelta(days=3))
        avr = r["divisions"]["avr"]
        self.assertEqual((avr["sent"], avr["purchases_from_outreach"], avr["net_revenue_cents"], avr["opt_outs"], avr["interested"]), (2, 1, 29700, 1, 1))
        self.assertEqual(avr["conversion_rate"], "50.0%")
        self.assertEqual(r["total_net_revenue_cents"], 29700 + 2499)
        self.assertEqual(r["divisions"]["gblc"]["net_revenue_cents"], 2499)  # Payhip sale counted for the Collection
        subj, text, html_body = report.render_report(r)
        self.assertIn("$321.99", subj)

    def test_unsubscribe_event_and_bounce_auto_pause(self):
        st, live = h.store(), h.settings(live=True)
        seed(st, live)
        st.add_event("u1", "unsubscribe", "link", {"email": "ada@clinic-one.example.com", "sig": sign(h.SECRET, "unsub", "ada@clinic-one.example.com")})
        st.add_event("u2", "unsubscribe", "link", {"email": "ben@lawfirm.example.com", "sig": "forged"})
        self.assertEqual(events.process_events(st, live), {"unsubscribe": 1, "unsubscribe:bad_signature": 1})
        self.assertTrue(st.is_suppressed("ada@clinic-one.example.com"))
        self.assertFalse(st.is_suppressed("ben@lawfirm.example.com"))
        now = datetime.now(timezone.utc).isoformat()
        for i in range(20):
            st.conn.execute("INSERT INTO sends (prospect_id, division, step, message_id, subject, sent_at, mode) VALUES (1,'avr',1,?,?,?,'live')",
                            (f"<m{i}>", "s", now))
        for i in range(2):
            st.conn.execute("INSERT INTO replies (id, from_email, received_at, category) VALUES (?,?,?, 'bounce')", (f"b{i}", "x@y", now))
        st.conn.commit()
        self.assertTrue(any("auto-pause" in b for b in compliance.deliverability_blockers(st, live)))

    def test_bounce_dsn_parsing(self):
        st, s = h.store(), h.settings()
        prospects.upsert_prospect(st, {"email": "gone@firm.example.com"}, "t", "cold_b2b")
        raw = (b"From: Mail Delivery Subsystem <mailer-daemon@outreach.example.com>\r\nSubject: Delivery Status Notification (Failure)\r\n"
               b"MIME-Version: 1.0\r\nContent-Type: multipart/report; report-type=delivery-status; boundary=XX\r\n\r\n"
               b"--XX\r\nContent-Type: text/plain\r\n\r\nYour message wasn't delivered.\r\n"
               b"--XX\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\nFinal-Recipient: rfc822; gone@firm.example.com\r\nAction: failed\r\n--XX--\r\n")
        self.assertEqual(replies.process_message(st, raw)["category"], "bounce")
        self.assertTrue(st.is_suppressed("gone@firm.example.com"))

    def test_unrelated_mail_is_not_stored(self):
        st = h.store()
        res = replies.process_message(st, b"From: friend@example.org\r\nSubject: lunch?\r\n\r\nAre you free Friday?\r\n")
        self.assertEqual(res["category"], "ignored")
        self.assertEqual(st.conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0], 0)

    def test_classifier(self):
        c = replies.classify
        self.assertEqual(c("a@b", "Out of Office", "I am away"), "out_of_office")
        self.assertEqual(c("a@b", "Re: hi", "Please remove me from your list"), "opt_out")
        self.assertEqual(c("a@b", "Re: hi", "This is spam, stop emailing me"), "complaint")
        self.assertEqual(c("a@b", "Re: hi", "no"), "opt_out")
        self.assertEqual(c("a@b", "Re: hi", "Can you send details?"), "interested")
        self.assertEqual(c("a@b", "Re: hi", "Who gave you my address?"), "needs_review")


class Cli(unittest.TestCase):
    def test_status_and_import_via_cli(self):
        import contextlib
        import io
        import os
        from gci_engine import cli
        data = tempfile.mkdtemp()
        path = h.write_csv([h.apollo_row("Gil", "Ott", "gil@broker.example.com", "Ott Realty", "Managing Broker", "Real Estate", "ott.example.com")])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["--data", data, "import-csv", str(path), "--consent", "cold_b2b"]), 0)
            self.assertEqual(cli.main(["--data", data, "verify"]), 0)
            self.assertEqual(cli.main(["--data", data, "segment"]), 0)
            self.assertEqual(cli.main(["--data", data, "status"]), 0)
            self.assertEqual(cli.main(["--data", data, "report"]), 0)
        out = buf.getvalue()
        self.assertIn('"rsa": 1', out)
        self.assertIn("LIVE_OUTREACH environment variable is not 'true'", out)
        self.assertTrue(Path(data, "engine.sqlite").exists())


if __name__ == "__main__":
    unittest.main()


class DroppedImports(unittest.TestCase):
    def test_import_dropped_and_suppress(self):
        import contextlib
        import io
        import shutil
        from gci_engine import cli
        data = Path(tempfile.mkdtemp())
        (data / "imports").mkdir()
        src = h.write_csv([h.apollo_row("Hal", "Kim", "hal@clinic9.example.com", "Clinic Nine", "Owner", "Chiropractic", "clinic9.example.com")])
        shutil.copy(src, data / "imports" / "pi__sd-clinics.csv")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["--data", str(data), "import-dropped"])
            cli.main(["--data", str(data), "suppress", "Hal@Clinic9.example.com"])
        self.assertTrue((data / "imports" / "done" / "pi__sd-clinics.csv").exists())
        from gci_engine.store import Store
        st = Store(data / "engine.sqlite")
        p = st.get_prospect_by_email("hal@clinic9.example.com")
        self.assertEqual((p["division"], p["status"]), ("pi", "suppressed"))
        self.assertTrue(st.is_suppressed("hal@clinic9.example.com"))
        st.close()
