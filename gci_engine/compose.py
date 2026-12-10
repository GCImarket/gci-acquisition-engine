"""Message composition: templates, personalization from real data only,
UTM-tagged links and the mandatory compliance footer."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

from .config import TEMPLATE_DIR

PLACEHOLDER = re.compile(r"\{([a-z0-9_]+)(\?)?\}")


class ComposeError(ValueError):
    """Raised when a message cannot be composed without inventing content."""


@dataclass
class Message:
    to: str
    subject: str
    body: str
    headers: dict
    division: str
    step: int
    utm_campaign: str


def load_template(name: str) -> tuple[str, str]:
    path = TEMPLATE_DIR / f"{name}.txt"
    text = path.read_text(encoding="utf-8")
    first, _, rest = text.partition("\n")
    if not first.startswith("Subject:"):
        raise ComposeError(f"template {name} must start with 'Subject:'")
    return first[len("Subject:"):].strip(), rest.strip("\n")


def render(template: str, values: dict) -> str:
    """Fill {key} placeholders. A missing required value raises; a line that
    contains only empty optional {key?} placeholders is removed."""
    out_lines = []
    for line in template.split("\n"):
        drop = False
        missing = []

        def sub(m):
            nonlocal drop
            key, optional = m.group(1), m.group(2)
            val = values.get(key, "")
            if val in ("", None):
                if optional:
                    drop = True
                    return ""
                missing.append(key)
                return ""
            return str(val)

        new = PLACEHOLDER.sub(sub, line)
        if missing:
            raise ComposeError("missing value for " + ", ".join(missing))
        if not drop:
            out_lines.append(new)
    text = "\n".join(out_lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def utm_link(url: str, source: str, campaign: str, content: str) -> str:
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query))
    q.update({"utm_source": source, "utm_medium": "email", "utm_campaign": campaign, "utm_content": content})
    return urlunparse(parts._replace(query=urlencode(q)))


def sign(secret: str, *parts: str) -> str:
    msg = "|".join(parts).encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()[:32]


def unsubscribe_url(base_url: str, secret: str, email: str) -> str:
    return f"{base_url.rstrip('/')}/unsubscribe?" + urlencode({"e": email, "s": sign(secret, "unsub", email)})


def footer(settings, unsub_url: str) -> str:
    lines = ["", "--", f"{settings.get('sender_name') or '[sender name]'}, {settings.get('company_name')}",
             settings.get("postal_address") or "[postal address required]",
             f"Not interested? Reply \"no\" and I won't email you again, or unsubscribe here: {unsub_url}"]
    return "\n".join(lines)


def personalization(prospect, division_key: str, settings) -> dict:
    div = settings.division(division_key)
    first = (prospect["first_name"] or "").strip()
    company = (prospect["company"] or "").strip()
    if not first:
        raise ComposeError("no first name; skipping rather than using a generic greeting")
    if not company:
        raise ComposeError("no company name")
    values = {"first_name": first, "company": company, "sender_name": settings.get("sender_name") or "[sender name]"}
    if div.get("requires_site_findings"):
        facts = json.loads(prospect["site_facts"] or "{}")
        findings = facts.get("findings") or []
        if facts.get("error") or not findings:
            raise ComposeError("no verified website findings; this division never sends a generic pitch")
        values["finding_1"] = findings[0][0].upper() + findings[0][1:]
        values["finding_2"] = (findings[1][0].upper() + findings[1][1:]) if len(findings) > 1 else ""
        # The follow-up template uses finding_1 mid-sentence.
        values["finding_1_inline"] = findings[0]
    return values


def compose(prospect, division_key: str, step: int, settings) -> Message:
    div = settings.division(division_key)
    seq = {s["step"]: s for s in div["sequence"]}
    if step not in seq:
        raise ComposeError(f"division {division_key} has no step {step}")
    subject_t, body_t = load_template(seq[step]["template"])
    values = personalization(prospect, division_key, settings)
    if step > 1 and "finding_1" in values:
        values["finding_1"] = values["finding_1_inline"]
    source = "apollo" if prospect["consent_basis"] == "cold_b2b" else "systeme"
    values["sales_link"] = utm_link(div["sales_url"], source, div.get("utm_campaign", division_key), f"step{step}")
    subject = render(subject_t, values)
    body = render(body_t, values)
    secret = settings.secret("GCI_SIGNING_SECRET") or "unset-signing-secret"
    base = settings.get("public_base_url") or "https://example.invalid"
    unsub = unsubscribe_url(base, secret, prospect["email"])
    body = body + "\n" + footer(settings, unsub)
    headers = {
        "List-Unsubscribe": f"<{unsub}>" + (f", <mailto:{settings.get('reply_to') or settings.get('sender_email')}?subject=unsubscribe>" if (settings.get('reply_to') or settings.get('sender_email')) else ""),
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }
    return Message(prospect["email"], subject, body, headers, division_key, step, div.get("utm_campaign", division_key))
