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

DODO_LIVE_API = "https://live.dodopayments.com"
DODO_TEST_API = "https://test.dodopayments.com"
PRO_COOKIE_NAME = "ts_pro_token"
PRO_PRICE_LABEL = "$1/month"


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


def dodo_api_key() -> str:
    return os.environ.get("DODO_PAYMENTS_API_KEY", "").strip()


def dodo_product_id() -> str:
    return os.environ.get("DODO_PRODUCT_ID", "").strip()


def dodo_configured() -> bool:
    return bool(dodo_api_key() and dodo_product_id())


def dodo_base_url() -> str:
    env = os.environ.get("DODO_PAYMENTS_ENVIRONMENT", "").strip().lower()
    key = dodo_api_key()
    if env == "test_mode" or key.startswith("dodo_test_"):
        return DODO_TEST_API
    return DODO_LIVE_API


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


def _dodo_request(method: str, path: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    key = dodo_api_key()
    if not key:
        raise RuntimeError("Dodo Payments is not configured (missing DODO_PAYMENTS_API_KEY).")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{dodo_base_url()}{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "TutorialShorts/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            msg = err_json.get("message") or err_json.get("error") or err_body
        except Exception:
            msg = err_body
        raise RuntimeError(f"Dodo Payments error ({exc.code}): {msg}")


def create_checkout_session(base_url: str) -> str:
    product_id = dodo_product_id()
    if not product_id:
        raise RuntimeError("Dodo Payments is missing DODO_PRODUCT_ID.")
    base = base_url.rstrip("/")
    res = _dodo_request(
        "POST",
        "/checkouts",
        {
            "product_cart": [{"product_id": product_id, "quantity": 1}],
            "return_url": f"{base}/?dodo_return=1",
        },
    )
    url = res.get("checkout_url") or res.get("url")
    if not url:
        raise RuntimeError("Dodo Payments did not return a checkout_url.")
    return url


def verify_checkout_result(subscription_id: str = "", payment_id: str = "") -> tuple[str, str]:
    sub_id = subscription_id.strip()
    pay_id = payment_id.strip()
    if sub_id:
        safe_sub = urllib.parse.quote(sub_id, safe="")
        sub = _dodo_request("GET", f"/subscriptions/{safe_sub}")
        if sub.get("status") == "active":
            email = (sub.get("customer") or {}).get("email") or "pro@member"
            return str(email), str(sub.get("subscription_id") or sub_id)
        if not pay_id:
            raise ValueError(f"Subscription is not active yet (status: {sub.get('status')}).")

    if pay_id:
        safe_pay = urllib.parse.quote(pay_id, safe="")
        pay = _dodo_request("GET", f"/payments/{safe_pay}")
        if pay.get("status") != "succeeded":
            raise ValueError(f"Payment has not succeeded yet (status: {pay.get('status')}).")
        email = (pay.get("customer") or {}).get("email") or pay.get("customer_email") or "pro@member"
        resolved_sub = str(pay.get("subscription_id") or sub_id or pay_id)
        return str(email), resolved_sub

    raise ValueError("Missing subscription_id or payment_id.")


def restore_subscription_by_email(email: str) -> tuple[str, str]:
    clean_email = email.strip().lower()
    if not clean_email:
        raise ValueError("Please enter a valid email address.")
    q_email = urllib.parse.quote(clean_email, safe="")
    cust_res = _dodo_request("GET", f"/customers?email={q_email}")
    customers = cust_res.get("items") or cust_res.get("data") or []
    for cust in customers:
        cid = cust.get("customer_id") or cust.get("id")
        if not cid:
            continue
        safe_cid = urllib.parse.quote(str(cid), safe="")
        sub_res = _dodo_request("GET", f"/subscriptions?customer_id={safe_cid}")
        subs = sub_res.get("items") or sub_res.get("data") or []
        for sub in subs:
            if sub.get("status") == "active":
                resolved_email = (sub.get("customer") or {}).get("email") or cust.get("email") or clean_email
                resolved_id = sub.get("subscription_id") or sub.get("id") or cid
                return str(resolved_email), str(resolved_id)
    raise ValueError("No active Pro subscription found for that email.")
