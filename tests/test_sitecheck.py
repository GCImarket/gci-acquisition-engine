import json
import unittest

from gci_engine import sitecheck
from tests import helpers as h


class SiteCheck(unittest.TestCase):
    def test_findings_from_bare_site(self):
        f = sitecheck.analyze(h.HTML_NO_SCHEMA, "http://clinic.example.com/", "User-agent: GPTBot\nDisallow: /\n", False, False)
        self.assertFalse(f["https"])
        self.assertEqual(f["ai_crawlers_blocked"], ["GPTBot"])
        joined = " | ".join(f["findings"])
        self.assertIn("robots.txt blocks AI assistants", f["findings"][0])
        self.assertIn("no structured data", joined)
        self.assertIn("no meta description", joined)
        self.assertIn("without HTTPS", joined)
        self.assertIn("sitemap", joined)

    def test_no_findings_for_well_built_site(self):
        f = sitecheck.analyze(h.HTML_GOOD, "https://good.example.com/", "User-agent: *\nAllow: /\nSitemap: https://good.example.com/sitemap.xml", True, True)
        self.assertEqual(f["business_schema"], ["chiropractor"])
        self.assertEqual(f["findings"], [])

    def test_wildcard_disallow_blocks_everyone(self):
        self.assertIn("ClaudeBot", sitecheck.robots_blocked_ai("User-agent: *\nDisallow: /"))
        self.assertEqual(sitecheck.robots_blocked_ai("User-agent: *\nDisallow: /admin"), [])
        # A specific allow group overrides the wildcard block for that bot
        blocked = sitecheck.robots_blocked_ai("User-agent: GPTBot\nAllow: /\n\nUser-agent: *\nDisallow: /")
        self.assertNotIn("GPTBot", blocked)

    def test_check_site_with_fallback_to_http_and_sitemap_from_robots(self):
        fetch = h.fake_fetch({
            "http://clinic.example.com": (200, h.HTML_NO_SCHEMA),
            "http://clinic.example.com/robots.txt": (200, "Sitemap: http://clinic.example.com/s.xml"),
        })
        f = sitecheck.check_site("clinic.example.com", fetch=fetch)
        self.assertTrue(f["sitemap"])
        self.assertFalse(f["https"])

    def test_unreachable_site(self):
        f = sitecheck.check_site("https://down.example.com", fetch=h.fake_fetch({}))
        self.assertIn("unreachable", f["error"])
        self.assertEqual(f["findings"], [])

    def test_check_all_only_for_divisions_needing_findings(self):
        st, s = h.store(), h.settings()
        from gci_engine import prospects
        prospects.upsert_prospect(st, {"email": "o@clinic.example.com", "website": "clinic.example.com"}, "t", "cold_b2b", "avr")
        prospects.upsert_prospect(st, {"email": "l@lib.example.com", "website": "lib.example.com"}, "t", "cold_b2b", "gblc")
        st.conn.execute("UPDATE prospects SET status='verified'")
        st.conn.commit()
        fetch = h.fake_fetch({"https://clinic.example.com": (200, h.HTML_NO_SCHEMA)})
        self.assertEqual(sitecheck.check_all(st, s, fetch=fetch)["checked"], 1)
        self.assertTrue(json.loads(st.get_prospect_by_email("o@clinic.example.com")["site_facts"])["findings"])
        self.assertEqual(st.get_prospect_by_email("l@lib.example.com")["site_facts"], "")


if __name__ == "__main__":
    unittest.main()


class Retry(unittest.TestCase):
    def test_unreachable_retried_then_rejected(self):
        from gci_engine import prospects
        st, s = h.store(), h.settings()
        prospects.upsert_prospect(st, {"email": "o@down.example.com", "website": "down.example.com"}, "t", "cold_b2b", "avr")
        st.conn.execute("UPDATE prospects SET status='verified'")
        st.conn.commit()
        for expected_attempts in (1, 2, 3):
            self.assertEqual(sitecheck.check_all(st, s, fetch=h.fake_fetch({}))["checked"], 1)
            p = st.get_prospect_by_email("o@down.example.com")
            self.assertEqual(json.loads(p["site_facts"])["attempts"], expected_attempts)
        self.assertEqual(p["status"], "rejected")
        self.assertEqual(sitecheck.check_all(st, s, fetch=h.fake_fetch({}))["checked"], 0)
