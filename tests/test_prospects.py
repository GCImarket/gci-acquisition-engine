import unittest

from gci_engine import prospects
from tests import helpers as h


class ImportAndDedupe(unittest.TestCase):
    def setUp(self):
        self.st = h.store()
        self.s = h.settings()

    def test_csv_header_mapping_and_dedupe(self):
        path = h.write_csv([
            h.apollo_row("Ada", "Lane", "ada@clinic-one.example.com", "Clinic One", "Owner", "Chiropractic", "clinic-one.example.com"),
            h.apollo_row("Ada", "Lane", "ADA@clinic-one.example.com ", "Clinic One", "Owner", "Chiropractic", "clinic-one.example.com"),
            h.apollo_row("Ada", "Lane", "a.lane@clinic-one.example.com", "Clinic One", "Owner", "Chiropractic", "www.clinic-one.example.com"),
            h.apollo_row("Bo", "Reed", "not-an-email", "X", "Owner", "Law", "x.example.com"),
        ])
        counts = prospects.import_csv(self.st, path, "apollo_csv", "cold_b2b")
        self.assertEqual(counts, {"inserted": 1, "duplicate": 2, "invalid": 1})
        p = self.st.get_prospect_by_email("ada@clinic-one.example.com")
        self.assertEqual(p["domain"], "clinic-one.example.com")
        self.assertEqual(p["country"], "United States")
        self.assertEqual(p["website"], "https://clinic-one.example.com")

    def test_consent_upgrades_never_downgrade(self):
        prospects.upsert_prospect(self.st, {"email": "c@shop.example.com"}, "apollo", "cold_b2b")
        self.assertEqual(prospects.upsert_prospect(self.st, {"email": "c@shop.example.com"}, "systeme", "opted_in")[0], "merged")
        self.assertEqual(self.st.get_prospect_by_email("c@shop.example.com")["consent_basis"], "opted_in")
        prospects.upsert_prospect(self.st, {"email": "c@shop.example.com"}, "apollo", "cold_b2b")
        self.assertEqual(self.st.get_prospect_by_email("c@shop.example.com")["consent_basis"], "opted_in")

    def test_suppressed_addresses_are_never_imported(self):
        self.st.suppress("gone@firm.example.com", "unsubscribe", "link")
        self.assertEqual(prospects.upsert_prospect(self.st, {"email": "gone@firm.example.com"}, "apollo", "cold_b2b")[0], "suppressed")


class Verification(unittest.TestCase):
    def setUp(self):
        self.st = h.store()
        self.s = h.settings()

    def _verify(self, email, status="Verified", country="United States", consent="cold_b2b"):
        prospects.upsert_prospect(self.st, {"email": email, "email_status": status, "country": country}, "t", consent)
        return prospects.verify_prospect(self.st.get_prospect_by_email(email), self.s)

    def test_rules(self):
        self.assertEqual(self._verify("owner@biz.example.com")[0], "pass")
        self.assertIn("consumer mailbox", self._verify("someone@gmail.com")[1])
        self.assertIn("needs 'verified'", self._verify("x@biz2.example.com", status="Guessed")[1])
        self.assertIn("US only", self._verify("x@biz3.example.com", country="Canada")[1])
        self.assertIn("role mailbox", self._verify("postmaster@biz4.example.com")[1])
        self.assertEqual(self._verify("fan@gmail.com", status="", country="", consent="opted_in")[0], "pass")
        self.assertIn("disposable", self._verify("x@mailinator.com")[1])

    def test_verify_all_sets_status(self):
        prospects.upsert_prospect(self.st, {"email": "ok@biz.example.com", "email_status": "verified", "country": "US"}, "t", "cold_b2b")
        prospects.upsert_prospect(self.st, {"email": "no@gmail.com", "email_status": "verified", "country": "US"}, "t", "cold_b2b")
        self.assertEqual(prospects.verify_all(self.st, self.s), {"pass": 1, "fail": 1})
        self.assertEqual(self.st.get_prospect_by_email("ok@biz.example.com")["status"], "verified")
        self.assertEqual(self.st.get_prospect_by_email("no@gmail.com")["status"], "rejected")


class Segmentation(unittest.TestCase):
    def setUp(self):
        self.st = h.store()
        self.s = h.settings()

    def _seg(self, **row):
        row.setdefault("email", f"{row.get('first_name', 'x')}@seg.example.com")
        prospects.upsert_prospect(self.st, {**row, "email_status": "verified"}, "t", "cold_b2b", row.pop("division", ""))
        return prospects.segment_prospect(self.st.get_prospect_by_email(row["email"]), self.s)

    def test_divisions(self):
        self.assertEqual(self._seg(first_name="a", title="Library Director", industry="Libraries")[0], "gblc")
        self.assertEqual(self._seg(first_name="b", title="Managing Broker", industry="Real Estate")[0], "rsa")
        self.assertEqual(self._seg(first_name="c", title="Owner", industry="Law Practice", website="x.example.com")[0], "avr")
        # A chiropractic owner fits both the Review and PI Practice Engine: priority picks the Review...
        self.assertEqual(self._seg(first_name="d", title="Owner", industry="Chiropractic")[0], "avr")
        # ...unless the saved search that found them was the PI search.
        self.assertEqual(self._seg(first_name="e", title="Owner", industry="Chiropractic", division="pi")[0], "pi")
        self.assertEqual(self._seg(first_name="f", title="Engineer", industry="Software")[0], "")

    def test_word_boundaries(self):
        # 'dc' must not match inside another word
        self.assertNotEqual(self._seg(first_name="g", title="Head of Adcopy", industry="Advertising")[0], "pi")


if __name__ == "__main__":
    unittest.main()
