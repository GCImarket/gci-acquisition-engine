"""Thin HTTP clients for GitHub (event storage), Apollo and Systeme.io.
Standard library only; every call has a timeout and limited retries."""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http_json(method: str, url: str, headers: dict | None = None, body=None, timeout: float = 20, retries: int = 2, opener=None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Accept": "application/json", "User-Agent": "gci-acquisition-engine/1.0", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    opener = opener or urllib.request.urlopen
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with opener(req, timeout=timeout) as resp:
                raw = resp.read().decode() or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode(errors="replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise ApiError(exc.code, text)
        except urllib.error.URLError:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise


class GitHubEventSink:
    """Writes each event as its own JSON file in the private data repository,
    so concurrent writers never conflict."""

    def __init__(self, repo: str, token: str, branch: str = "main", opener=None):
        self.repo, self.token, self.branch, self.opener = repo, token, branch, opener

    def write(self, path: str, record: dict) -> None:
        url = f"https://api.github.com/repos/{self.repo}/contents/{path}"
        body = {"message": f"event {path.rsplit('/', 1)[-1]}", "branch": self.branch,
                "content": base64.b64encode(json.dumps(record, sort_keys=True, indent=1).encode()).decode()}
        try:
            http_json("PUT", url, {"Authorization": f"Bearer {self.token}", "X-GitHub-Api-Version": "2022-11-28"}, body, opener=self.opener)
        except ApiError as exc:
            if exc.status == 422 and "sha" in exc.body:
                return  # same event already stored (webhook retry): idempotent
            raise


class LocalEventSink:
    def __init__(self, root):
        from pathlib import Path
        self.root = Path(root)

    def write(self, path: str, record: dict) -> None:
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_text(json.dumps(record, sort_keys=True, indent=1), encoding="utf-8")


class ApolloClient:
    """Apollo REST API. Searching people does not reveal emails; enrichment
    (people/match) reveals a verified email and uses Apollo credits, so it is
    capped by the caller. API availability depends on the Apollo plan."""

    BASE = "https://api.apollo.io/api/v1"

    def __init__(self, api_key: str, opener=None):
        self.key, self.opener = api_key, opener

    def _h(self):
        return {"x-api-key": self.key, "Cache-Control": "no-cache"}

    def search_people(self, filters: dict, page: int = 1, per_page: int = 25) -> dict:
        return http_json("POST", f"{self.BASE}/mixed_people/api_search", self._h(), {**filters, "page": page, "per_page": per_page}, opener=self.opener)

    def enrich(self, person_id: str) -> dict:
        return http_json("POST", f"{self.BASE}/people/match", self._h(), {"id": person_id, "reveal_personal_emails": False}, opener=self.opener)


def apollo_person_to_row(person: dict) -> dict:
    org = person.get("organization") or {}
    return {
        "first_name": person.get("first_name") or "",
        "last_name": person.get("last_name") or "",
        "title": person.get("title") or "",
        "company": org.get("name") or "",
        "website": org.get("website_url") or "",
        "industry": org.get("industry") or "",
        "email": person.get("email") or "",
        "email_status": person.get("email_status") or "",
        "city": person.get("city") or "",
        "state": person.get("state") or "",
        "country": person.get("country") or "",
        "source_ref": person.get("id") or "",
    }


class SystemeClient:
    BASE = "https://api.systeme.io/api"

    def __init__(self, api_key: str, opener=None):
        self.key, self.opener = api_key, opener

    def _h(self):
        return {"X-API-Key": self.key}

    def contacts(self, limit: int = 100):
        """Yields all contacts (cursor pagination)."""
        after = None
        while True:
            url = f"{self.BASE}/contacts?limit={limit}" + (f"&startingAfter={after}" if after else "")
            data = http_json("GET", url, self._h(), opener=self.opener)
            items = data.get("items") or []
            yield from items
            if not data.get("hasMore") or not items:
                return
            after = items[-1].get("id")

    def tags(self) -> dict:
        data = http_json("GET", f"{self.BASE}/tags?limit=100", self._h(), opener=self.opener)
        return {t["name"]: t["id"] for t in data.get("items") or []}

    def create_tag(self, name: str) -> int:
        return http_json("POST", f"{self.BASE}/tags", self._h(), {"name": name}, opener=self.opener)["id"]

    def add_tag(self, contact_id: int, tag_id: int) -> None:
        http_json("POST", f"{self.BASE}/contacts/{contact_id}/tags", self._h(), {"tagId": tag_id}, opener=self.opener)


def systeme_contact_to_row(c: dict) -> dict:
    fields = {f.get("slug"): f.get("value") for f in c.get("fields") or [] if isinstance(f, dict)}
    return {"email": c.get("email") or "", "first_name": fields.get("first_name") or "",
            "last_name": fields.get("surname") or fields.get("last_name") or "", "country": fields.get("country") or "",
            "source_ref": str(c.get("id") or ""), "tags": [t.get("name") for t in c.get("tags") or [] if isinstance(t, dict)]}
