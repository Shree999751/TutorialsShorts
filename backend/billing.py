import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

STRIPE_API = "https://api.stripe.com/v1"
PRO_COOKIE_NAME = "ts_pro_token"
PRO_PRICE_CENTS = 100  # $1.00 / month


def get_pro_secret(data_dir: Path) -> bytes:
    env_secret = os.environ.get("PRO_TOKEN_SECRET") or os.environ.get("PRO_SECRET")
    if env_secret:
        return env_secret.strip().encode("utf-8")
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_file = data_dir / ".pro_secret"
    if secret_file.exists():
        return secret_file.read_bytes().strip()
    token = secrets.token_hex(32).encode("utf-8")
    secret_file.write_bytes(token)
    return token


def stripe_secret_key() -> str:
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def stripe_configured() -> bool:
    return bool(stripe_secret_key())


def sign_pro_token(email: str, sub_id: str, secret: bytes, days: int = 32) -> str:
    payload = {
        "email": email,
        "sub_id": sub_id,
        "exp": int(time.time()) + days * 86400,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_pro_token(token: Optional[str], secret: bytes) -> Optional[dict[str, Any]]:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret, b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _stripe_request(method: str, path: str, form_data: Optional[dict[str, str]] = None) -> dict[str, Any]:
    key = stripe_secret_key()
    if not key:
        raise RuntimeError("Stripe is not configured. Set STRIPE_SECRET_KEY in environment variables.")
    auth = base64.b64encode(f"{key}:".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(form_data).encode("utf-8") if form_data else None
    req = urllib.request.Request(
        f"{STRIPE_API}{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            msg = json.loads(err_body).get("error", {}).get("message") or err_body
        except Exception:
            msg = err_body
        raise RuntimeError(f"Stripe error: {msg}")


def create_checkout_session(base_url: str) -> str:
    base = base_url.rstrip("/")
    data = {
        "mode": "subscription",
        "success_url": f"{base}/?pro_session={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base}/?pro_canceled=1",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(PRO_PRICE_CENTS),
        "line_items[0][price_data][recurring][interval]": "month",
        "line_items[0][price_data][product_data][name]": "Tutorial Shorts Pro",
        "line_items[0][price_data][product_data][description]": "Unlimited MP4 & SRT reel downloads",
        "line_items[0][quantity]": "1",
    }
    res = _stripe_request("POST", "/checkout/sessions", data)
    url = res.get("url")
    if not url:
        raise RuntimeError("Stripe did not return a Checkout URL.")
    return url


def verify_checkout_session(session_id: str) -> tuple[str, str]:
    safe_id = urllib.parse.quote(session_id.strip(), safe="")
    sess = _stripe_request("GET", f"/checkout/sessions/{safe_id}")
    if sess.get("payment_status") != "paid" and sess.get("status") != "complete":
        raise RuntimeError("Subscription payment is not completed yet.")
    email = (sess.get("customer_details") or {}).get("email") or sess.get("customer_email") or "pro@member"
    sub_id = str(sess.get("subscription") or sess.get("id") or "")
    return email, sub_id


def restore_subscription_by_email(email: str) -> tuple[str, str]:
    q_email = urllib.parse.quote(email.strip().lower(), safe="")
    customers = _stripe_request("GET", f"/customers?email={q_email}&limit=5").get("data", [])
    for cust in customers:
        cid = cust.get("id")
        if not cid:
            continue
        subs = _stripe_request("GET", f"/subscriptions?customer={cid}&status=active&limit=5").get("data", [])
        if subs:
            return cust.get("email") or email.strip().lower(), subs[0]["id"]
        trialing = _stripe_request("GET", f"/subscriptions?customer={cid}&status=trialing&limit=5").get("data", [])
        if trialing:
            return cust.get("email") or email.strip().lower(), trialing[0]["id"]
    raise RuntimeError("No active $1/month Pro subscription found for that email.")
