"""Verification and normalization of incoming webhooks from Stripe, Payhip
and Systeme.io into the engine's event format:

    {"id", "type": "purchase"|"refund"|"optin", "source", "email", "product",
     "amount_cents", "currency", "occurred_at", "utm": {...}}
"""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timezone


class SignatureError(ValueError):
    pass


def _iso(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ---------------- Stripe ----------------
def verify_stripe(payload: bytes, sig_header: str, secret: str, tolerance: int = 300, now: int | None = None) -> None:
    """Stripe-Signature: t=<ts>,v1=<hex>[,v1=...]; HMAC-SHA256 of '<t>.<payload>'."""
    if not secret:
        raise SignatureError("STRIPE_WEBHOOK_SECRET not configured")
    parts = {}
    for item in (sig_header or "").split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts["t"][0])
    except (KeyError, ValueError, IndexError):
        raise SignatureError("missing timestamp")
    now = int(now if now is not None else time.time())
    if abs(now - ts) > tolerance:
        raise SignatureError("timestamp outside tolerance")
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, v) for v in parts.get("v1", [])):
        raise SignatureError("signature mismatch")


def normalize_stripe(event: dict) -> dict | None:
    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}
    base = {"source": "stripe", "id": f"stripe:{event.get('id', '')}", "occurred_at": _iso(event.get("created"))}
    if etype == "checkout.session.completed":
        if obj.get("payment_status") not in ("paid", "no_payment_required"):
            return None
        details = obj.get("customer_details") or {}
        meta = obj.get("metadata") or {}
        return {**base, "type": "purchase", "email": (details.get("email") or obj.get("customer_email") or "").lower(),
                "product": meta.get("product") or meta.get("division") or obj.get("client_reference_id") or "stripe checkout",
                "amount_cents": int(obj.get("amount_total") or 0), "currency": obj.get("currency") or "usd",
                "division": meta.get("division", ""), "utm": {k: v for k, v in meta.items() if k.startswith("utm_")}}
    if etype == "invoice.paid":
        lines = ((obj.get("lines") or {}).get("data") or [{}])
        return {**base, "type": "purchase", "email": (obj.get("customer_email") or "").lower(),
                "product": (lines[0].get("description") if lines else "") or "subscription invoice",
                "amount_cents": int(obj.get("amount_paid") or 0), "currency": obj.get("currency") or "usd", "utm": {}}
    if etype == "charge.refunded":
        billing = obj.get("billing_details") or {}
        return {**base, "type": "refund", "email": (billing.get("email") or obj.get("receipt_email") or "").lower(),
                "product": "", "amount_cents": int(obj.get("amount_refunded") or 0), "currency": obj.get("currency") or "usd",
                "ref": obj.get("payment_intent") or obj.get("id"), "utm": {}}
    return None


# ---------------- Payhip ----------------
def verify_payhip(event: dict, api_key: str) -> None:
    """Payhip includes a `signature` field: the SHA-256 hash of the store's API key."""
    if not api_key:
        raise SignatureError("PAYHIP_API_KEY not configured")
    expected = hashlib.sha256(api_key.encode()).hexdigest()
    if not hmac.compare_digest(str(event.get("signature", "")), expected):
        raise SignatureError("signature mismatch")


def normalize_payhip(event: dict) -> dict | None:
    etype = event.get("type", "")
    items = event.get("items") or []
    product = ", ".join(i.get("product_name", "") for i in items if i.get("product_name")) or "payhip product"
    # The Payhip store sells the Global Black Legacy Collection books and documentaries.
    base = {"source": "payhip", "email": (event.get("email") or "").lower(), "product": product,
            "currency": (event.get("currency") or "usd").lower(), "division": "gblc", "utm": {}}
    if etype == "paid":
        return {**base, "id": f"payhip:{event.get('id', '')}", "type": "purchase",
                "amount_cents": int(event.get("price") or 0), "occurred_at": _iso(event.get("date"))}
    if etype == "refunded":
        return {**base, "id": f"payhip-refund:{event.get('id', '')}", "type": "refund", "ref": f"payhip:{event.get('id', '')}",
                "amount_cents": int(event.get("amount_refunded") or 0), "occurred_at": _iso(event.get("date_refunded") or event.get("date"))}
    if etype == "subscription.created":
        return {**base, "id": f"payhip-sub:{event.get('subscription_id', event.get('id', ''))}", "type": "purchase",
                "amount_cents": int(event.get("price") or 0), "occurred_at": _iso(event.get("date_created") or event.get("date"))}
    return None


# ---------------- Systeme.io ----------------
def _find_email(node) -> str:
    if isinstance(node, dict):
        for k, v in node.items():
            if k.lower() in ("email", "customer_email", "contact_email") and isinstance(v, str) and "@" in v:
                return v.lower()
        for v in node.values():
            found = _find_email(v)
            if found:
                return found
    elif isinstance(node, list):
        for v in node:
            found = _find_email(v)
            if found:
                return found
    return ""


def _find_first(node, keys: tuple[str, ...]):
    if isinstance(node, dict):
        for k, v in node.items():
            if k in keys and v not in (None, ""):
                return v
        for v in node.values():
            r = _find_first(v, keys)
            if r not in (None, ""):
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_first(v, keys)
            if r not in (None, ""):
                return r
    return None


def normalize_systeme(event: dict, event_id: str) -> dict | None:
    """Systeme.io sends sale and opt-in webhooks whose exact shape varies by
    trigger; extract defensively and keep the raw payload for audit."""
    etype = str(event.get("type") or event.get("event") or "").lower()
    email = _find_email(event)
    if not email:
        return None
    is_sale = "sale" in etype or "order" in etype or _find_first(event, ("order", "orderItem", "amount", "price")) is not None and "contact" not in etype
    if is_sale:
        amount = _find_first(event, ("amount", "price", "total"))
        try:  # Systeme.io amounts are in currency units (297 or 297.00 = $297)
            cents = int(round(float(amount) * 100)) if amount is not None else 0
        except (TypeError, ValueError):
            cents = 0
        product = _find_first(event, ("offerPriceName", "productName", "name", "funnelStepName")) or "systeme.io offer"
        return {"id": f"systeme:{event_id}", "source": "systeme", "type": "purchase", "email": email, "product": str(product),
                "amount_cents": cents, "currency": str(_find_first(event, ("currency",)) or "usd").lower(),
                "occurred_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(), "utm": {}}
    tags = _find_first(event, ("tags", "tag")) or []
    return {"id": f"systeme-optin:{event_id}", "source": "systeme", "type": "optin", "email": email,
            "first_name": str(_find_first(event, ("first_name", "firstName")) or ""),
            "last_name": str(_find_first(event, ("surname", "last_name", "lastName")) or ""),
            "tags": tags if isinstance(tags, list) else [tags],
            "occurred_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
