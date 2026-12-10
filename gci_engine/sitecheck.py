"""Public website check for the AI Visibility Review.

Fetches only a business's public homepage, robots.txt, llms.txt and
sitemap.xml, and reports observable facts. Every personalization line in an
AI Visibility Review email comes from these facts; nothing is invented.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

AI_CRAWLERS = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-SearchBot", "PerplexityBot", "Google-Extended", "CCBot"]
BUSINESS_SCHEMA_TYPES = {
    "localbusiness", "organization", "professionalservice", "medicalbusiness", "medicalclinic",
    "physician", "dentist", "chiropractor", "legalservice", "attorney", "realestateagent",
    "homeandconstructionbusiness", "store", "restaurant", "healthandbeautybusiness",
    "financialservice", "insuranceagency", "accountingservice", "plumber", "electrician",
    "roofingcontractor", "hvacbusiness", "generalcontractor", "autorepair",
}


class _HomepageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self._in_title = False
        self._in_jsonld = False
        self._jsonld_buf = []
        self.jsonld_blocks: list[str] = []
        self.meta: dict[str, str] = {}
        self.h1_count = 0
        self.has_viewport = False

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name:
                self.meta[name] = a.get("content", "")
            if name == "viewport":
                self.has_viewport = True
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld = True
            self._jsonld_buf = []
        elif tag == "h1":
            self.h1_count += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld_blocks.append("".join(self._jsonld_buf))

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._in_jsonld:
            self._jsonld_buf.append(data)


def _schema_types(blocks: list[str]) -> set[str]:
    types: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            t = node.get("@type")
            if isinstance(t, str):
                types.add(t.lower())
            elif isinstance(t, list):
                types.update(str(x).lower() for x in t)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for b in blocks:
        try:
            walk(json.loads(b))
        except (ValueError, TypeError):
            continue
    return types


def robots_blocked_ai(robots_txt: str) -> list[str]:
    """AI crawlers that robots.txt disallows from the whole site ('Disallow: /')."""
    blocked = []
    groups: list[tuple[list[str], list[str]]] = []
    agents: list[str] = []
    rules: list[str] = []
    for line in robots_txt.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = (s.strip() for s in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(val.lower())
        elif key in ("disallow", "allow"):
            rules.append(f"{key}:{val}")
    if agents:
        groups.append((agents, rules))
    for bot in AI_CRAWLERS:
        specific = [r for a, r in groups if bot.lower() in a]
        applicable = specific[0] if specific else next((r for a, r in groups if "*" in a), [])
        if "disallow:/" in [r.replace(" ", "") for r in applicable] and "allow:/" not in [r.replace(" ", "") for r in applicable]:
            # Only report bots named explicitly, or a site-wide block for everyone.
            blocked.append(bot)
    return blocked


def analyze(homepage_html: str, final_url: str, robots_txt: str | None, llms_txt_found: bool, sitemap_found: bool) -> dict:
    p = _HomepageParser()
    try:
        p.feed(homepage_html)
    except Exception:  # malformed HTML: report what was parsed
        pass
    types = _schema_types(p.jsonld_blocks)
    business_types = sorted(t for t in types if t in BUSINESS_SCHEMA_TYPES)
    desc = p.meta.get("description", "").strip()
    facts = {
        "final_url": final_url,
        "https": urlparse(final_url).scheme == "https",
        "title": re.sub(r"\s+", " ", p.title).strip(),
        "meta_description": desc,
        "schema_types": sorted(types),
        "business_schema": business_types,
        "robots_found": robots_txt is not None,
        "ai_crawlers_blocked": robots_blocked_ai(robots_txt or "") if robots_txt else [],
        "llms_txt": llms_txt_found,
        "sitemap": sitemap_found,
        "h1_count": p.h1_count,
        "mobile_viewport": p.has_viewport,
    }
    facts["findings"] = findings_from_facts(facts)
    return facts


def findings_from_facts(f: dict) -> list[str]:
    """Plain, verifiable statements about issues observed. Order = importance."""
    out = []
    if f["ai_crawlers_blocked"]:
        out.append("your robots.txt blocks AI assistants' crawlers (" + ", ".join(f["ai_crawlers_blocked"][:3]) + "), so tools like ChatGPT may not be able to read your site")
    if not f["business_schema"]:
        out.append("your homepage has no structured data (schema.org) telling search engines and AI assistants what your business is, where it is, and what it offers")
    if not f["meta_description"]:
        out.append("your homepage has no meta description, so search engines and AI tools have to guess how to summarize you")
    if not f["https"]:
        out.append("your site loads without HTTPS, which browsers flag as not secure")
    if not f["sitemap"]:
        out.append("I couldn't find a sitemap.xml, which helps search engines find all your pages")
    if not f["title"]:
        out.append("your homepage has no page title")
    if not f["mobile_viewport"]:
        out.append("your homepage isn't set up for mobile screens (no viewport tag)")
    return out


def _fetch(url: str, timeout: float, ua: str, max_bytes: int = 2_000_000) -> tuple[int, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "text/html,text/plain,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(max_bytes)
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.status, body.decode(charset, errors="replace"), resp.geturl()


def check_site(website: str, timeout: float = 10, ua: str = "GCI-AI-Visibility-Check/1.0", fetch=_fetch) -> dict:
    """Run the check against a live website. `fetch` is injectable for tests."""
    if "://" not in website:
        website = "https://" + website
    try:
        status, html, final_url = fetch(website, timeout, ua)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if website.startswith("https://"):
            try:
                status, html, final_url = fetch("http://" + website[len("https://"):], timeout, ua)
            except (urllib.error.URLError, OSError, ValueError) as exc2:
                return {"error": f"site unreachable: {exc2}", "findings": []}
        else:
            return {"error": f"site unreachable: {exc}", "findings": []}
    if status >= 400:
        return {"error": f"homepage returned HTTP {status}", "findings": []}
    base = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}/"

    def optional(path: str) -> str | None:
        try:
            s, body, _ = fetch(urljoin(base, path), timeout, ua)
            return body if s < 400 else None
        except (urllib.error.URLError, OSError, ValueError):
            return None

    robots = optional("robots.txt")
    llms = optional("llms.txt")
    sitemap = optional("sitemap.xml")
    sitemap_found = bool(sitemap and "<urlset" in sitemap or sitemap and "<sitemapindex" in sitemap)
    if not sitemap_found and robots and re.search(r"(?im)^\s*sitemap\s*:", robots):
        sitemap_found = True
    return analyze(html, final_url, robots, bool(llms and llms.strip()), sitemap_found)


def check_all(store, settings, limit: int = 40, fetch=_fetch) -> dict:
    """Run site checks for verified prospects in divisions that need findings."""
    divisions = [k for k, d in settings.divisions.items() if d.get("requires_site_findings") and d.get("enabled")]
    if not divisions:
        return {"checked": 0}
    qs = ",".join("?" for _ in divisions)
    rows = store.prospects(
        f"status='verified' AND website!='' AND division IN ({qs}) AND "
        "(site_facts='' OR (site_facts LIKE '%\"error\"%' AND site_facts NOT LIKE '%\"attempts\": 3%'))",
        tuple(divisions),
    )[:limit]
    sc = settings.get("sitecheck", {})
    counts = {"checked": 0, "with_findings": 0, "errors": 0}
    for p in rows:
        facts = check_site(p["website"], sc.get("timeout_seconds", 10), sc.get("user_agent", "GCI-AI-Visibility-Check/1.0"), fetch)
        if facts.get("error"):  # retried on later runs, at most 3 attempts in total
            prev = json.loads(p["site_facts"] or "{}")
            facts["attempts"] = int(prev.get("attempts", 0)) + 1
            if facts["attempts"] >= 3:
                store.update_prospect(p["id"], status="rejected", verify_reason="website unreachable after 3 checks")
        store.update_prospect(p["id"], site_facts=json.dumps(facts, sort_keys=True))
        counts["checked"] += 1
        if facts.get("error"):
            counts["errors"] += 1
        elif facts["findings"]:
            counts["with_findings"] += 1
    return counts
