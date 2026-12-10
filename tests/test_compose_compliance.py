import json
import unittest
from datetime import datetime, timedelta, timezone

from gci_engine import compliance, prospects
from gci_engine.compose import ComposeError, compose, render
from tests import helpers as h

FINDINGS = {"findings": ["your homepage has no structured data (schema.org) telling search engines and AI assistants what your business is",
                         "your homepage has no meta description, so search engines and AI tools have to guess how to summarize you"]}


def make(st, email="ada@clinic.example.com", division="avr", facts=FINDINGS, country="United States", approved=True):
    local, domain = email.split("@")
    prospects.upsert_prospect(st, {"email": email, "first_name": "Ada", "last_name": "Lane-" + local, "company": "Clinic One",
                                   "email_status": "verified", "country": country, "website": domain},
                              "apollo", "cold_b2b", division)
    p = st.get_prospect_by_email(email)
    st.update_prospect(p["id"], status="approved", verify_result="pass", site_facts=json.dumps(facts))
    if approved:
        st.conn.execute("INSERT OR IGNORE INTO batches (id, created_at) VALUES ('b1', ?)", (datetime.now(timezone.utc).isoformat(),))
        st.conn.execute("INSERT INTO batch_items (batch_id, prospect_id, division, subject, body, decision) VALUES ('b1',?,?,?,?, 'approved')",
                        (p["id"], division, "s", "b"))
        st.conn.commit()
    return st.get_prospect(p["id"])


class Render(unittest.TestCase):
    def test_optional_lines_dropped_required_raise(self):
        self.assertEqual(render("a {x}\n- {y?}\nb", {"x": "1"}), "a 1\nb")
        with self.assertRaises(ComposeError):
            render("hello {first_name}", {})


class Compose(unittest.TestCase):
    def setUp(self):
        self.st, self.s = h.store(), h.settings()

    def test_avr_uses_real_findings_footer_and_unsubscribe(self):
        msg = compose(make(self.st), "avr", 1, self.s)
        self.assertEqual(msg.subject, "A quick AI visibility note for Clinic One")
        self.assertIn("- Your homepage has no structured data", msg.body)
        self.assertIn("- Your homepage has no meta description", msg.body)
        self.assertIn("utm_source=apollo&utm_medium=email&utm_campaign=avr-local&utm_content=step1", msg.body)
        self.assertIn("100 Example Street", msg.body)
        self.assertIn("https://receiver.example.com/unsubscribe?e=ada%40clinic.example.com&s=", msg.body)
        self.assertIn("List-Unsubscribe=One-Click", msg.headers["List-Unsubscribe-Post"])

    def test_avr_never_sends_generic_pitch(self):
        with self.assertRaises(ComposeError):
            compose(make(self.st, facts={"findings": []}), "avr", 1, self.s)
        with self.assertRaises(ComposeError):
            compose(make(self.st, email="z@x.example.com", facts={"error": "site unreachable", "findings": []}), "avr", 1, self.s)

    def test_single_finding_drops_second_bullet(self):
        msg = compose(make(self.st, facts={"findings": ["your site loads without HTTPS, which browsers flag as not secure"]}), "avr", 1, self.s)
        self.assertEqual(msg.body.count("\n- "), 1)

    def test_followup_uses_inline_finding(self):
        msg = compose(make(self.st), "avr", 2, self.s)
        self.assertIn("was that your homepage has no structured data", msg.body)

    def test_all_division_templates_render(self):
        for div in ("gblc", "pi", "rsa", "piai", "promo"):
            for step in [s["step"] for s in self.s.division(div)["sequence"]]:
                p = make(self.st, email=f"{div}{step}@org.example.com", division=div, approved=False)
                msg = compose(p, div, step, self.s)
                self.assertTrue(msg.subject and "{" not in msg.body, (div, step))


class Gate(unittest.TestCase):
    def setUp(self):
        self.st, self.s = h.store(), h.settings()

    def test_clean_message_passes(self):
        p = make(self.st)
        self.assertEqual(compliance.check_message(self.st, self.s, p, compose(p, "avr", 1, self.s)), [])

    def test_blocks(self):
        p = make(self.st, approved=False)
        msg = compose(p, "avr", 1, self.s)
        self.assertIn("prospect has not been approved by the owner", compliance.check_message(self.st, self.s, p, msg))
        self.st.suppress(p["email"], "unsubscribe", "link")
        v = compliance.check_message(self.st, self.s, self.st.get_prospect(p["id"]), msg)
        self.assertIn("recipient is on the suppression list", v)

    def test_content_rules(self):
        p = make(self.st)
        msg = compose(p, "avr", 1, self.s)
        msg.subject = "Re: following up"
        msg.body = msg.body + "\nResults guaranteed!"
        v = compliance.check_message(self.st, self.s, p, msg)
        self.assertIn("subject line pretends to be a reply or forward", v)
        self.assertTrue(any("unsupported claim" in x for x in v))

    def test_unconfigured_links_and_footer_block(self):
        s = h.settings(env={"GCI_SIGNING_SECRET": "x"})
        p = make(self.st)
        msg = compose(p, "avr", 1, s)
        v = compliance.check_message(self.st, s, p, msg)
        self.assertIn("sales link or public base URL is not configured", v)
        self.assertIn("footer is missing sender name or postal address", v)

    def test_non_us_and_disabled_division(self):
        p = make(self.st, country="Canada")
        self.assertIn("cold outreach is limited to US businesses", compliance.check_message(self.st, self.s, p, compose(p, "avr", 1, self.s)))
        p2 = make(self.st, email="pi@ai.example.com", division="piai", approved=False)
        v = compliance.check_message(self.st, self.s, p2, compose(p2, "piai", 1, self.s))
        self.assertTrue(any("disabled" in x for x in v))
        self.assertIn("division 'piai' allows opted-in contacts only", v)

    def test_frequency(self):
        p = make(self.st)
        now = datetime(2026, 12, 14, 17, tzinfo=timezone.utc)  # Monday
        self.st.conn.execute("INSERT INTO sends (prospect_id, division, step, message_id, subject, sent_at, mode) VALUES (?,?,?,?,?,?, 'live')",
                             (p["id"], "avr", 1, "<m1>", "s", (now - timedelta(days=1)).isoformat()))
        self.st.conn.commit()
        v = compliance.check_message(self.st, self.s, p, compose(p, "avr", 2, self.s), now)
        self.assertIn("too soon after the previous email", v)
        later = now + timedelta(days=4)
        self.assertEqual(compliance.check_message(self.st, self.s, p, compose(p, "avr", 2, self.s), later), [])
        self.assertIn("step 1 was already sent", compliance.check_message(self.st, self.s, p, compose(p, "avr", 1, self.s), later))

    def test_campaign_window(self):
        p = make(self.st, email="lib@school.example.com", division="gblc")
        msg = compose(p, "gblc", 1, self.s)
        self.assertEqual(compliance.check_message(self.st, self.s, p, msg, datetime(2027, 1, 10, tzinfo=timezone.utc)), [])
        self.assertTrue(any("campaign window" in x for x in compliance.check_message(self.st, self.s, p, msg, datetime(2027, 3, 1, tzinfo=timezone.utc))))

    def test_live_blocked_by_default(self):
        b = compliance.authorization_blockers(h.settings())
        self.assertIn("LIVE_OUTREACH environment variable is not 'true'", b)
        self.assertIn("config/authorization.json: live_outreach_authorized is false", b)
        self.assertEqual(compliance.authorization_blockers(h.settings(live=True)), [])

    def test_business_days_and_ramp(self):
        fri = datetime(2026, 12, 18, tzinfo=timezone.utc)
        self.assertEqual(compliance.add_business_days(fri, 3).weekday(), 2)  # Wednesday
        self.assertEqual(compliance.daily_cap(self.st, self.s), 20)


if __name__ == "__main__":
    unittest.main()
