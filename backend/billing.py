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
RAZORPAY_API = "https://api.razorpay.com/v1"
PRO_COOKIE_NAME = "ts_pro_token"
PRO_INR_PAISE = int(os.environ.get("RAZORPAY_INR_PAISE", "8500"))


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


def razorpay_key_id() -> str:
    return os.environ.get("RAZORPAY_KEY_ID", "").strip()


def razorpay_key_secret() -> str:
    return os.environ.get("RAZORPAY_KEY_SECRET", "").strip()


def razorpay_configured() -> bool:
    return bool(razorpay_key_id() and razorpay_key_secret())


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


def _json_request(method: str, url: str, headers: dict[str, str], payload: Optional[dict[str, Any]] = None, provider: str = "Billing") -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "TutorialShorts/1.0",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            err_obj = err_json.get("error")
            if isinstance(err_obj, dict):
                msg = err_obj.get("description") or err_obj.get("message") or err_body
            else:
                msg = err_json.get("message") or err_obj or err_body
        except Exception:
            msg = err_body
        raise RuntimeError(f"{provider} error ({exc.code}): {msg}")


def _dodo_request(method: str, path: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    key = dodo_api_key()
    if not key:
        raise RuntimeError("Dodo Payments is not configured (missing DODO_PAYMENTS_API_KEY).")
    return _json_request(method, f"{dodo_base_url()}{path}", {"Authorization": f"Bearer {key}"}, payload, "Dodo Payments")


def _razorpay_request(method: str, path: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    kid, ksec = razorpay_key_id(), razorpay_key_secret()
    if not kid or not ksec:
        raise RuntimeError("Razorpay is not configured (missing RAZORPAY_KEY_ID or RAZORPAY_KEY_SECRET).")
    auth = base64.b64encode(f"{kid}:{ksec}".encode("utf-8")).decode("ascii")
    return _json_request(method, f"{RAZORPAY_API}{path}", {"Authorization": f"Basic {auth}"}, payload, "Razorpay")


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


def _get_or_create_razorpay_plan(data_dir: Path) -> str:
    env_plan = os.environ.get("RAZORPAY_PLAN_ID", "").strip()
    if env_plan:
        return env_plan
    plan_file = data_dir / f".razorpay_plan_{PRO_INR_PAISE}.txt"
    if plan_file.exists():
        cached = plan_file.read_text(encoding="utf-8").strip()
        if cached:
            return cached
    plan = _razorpay_request(
        "POST",
        "/plans",
        {
            "period": "monthly",
            "interval": 1,
            "item": {
                "name": "Tutorial Shorts Offline Downloads",
                "amount": PRO_INR_PAISE,
                "currency": "INR",
                "description": "Monthly access to 9:16 MP4 and SRT reel downloads",
            },
        },
    )
    plan_id = plan.get("id")
    if not plan_id:
        raise RuntimeError("Razorpay did not return a plan ID.")
    data_dir.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(plan_id, encoding="utf-8")
    return plan_id


def create_razorpay_checkout(data_dir: Path) -> dict[str, Any]:
    kid = razorpay_key_id()
    try:
        plan_id = _get_or_create_razorpay_plan(data_dir)
        sub = _razorpay_request(
            "POST",
            "/subscriptions",
            {"plan_id": plan_id, "total_count": 120, "customer_notify": 1},
        )
        return {
            "provider": "razorpay",
            "mode": "subscription",
            "key_id": kid,
            "subscription_id": sub["id"],
            "amount": PRO_INR_PAISE,
            "currency": "INR",
        }
    except RuntimeError:
        # Fallback to a 30-day INR order if Subscriptions e-Mandate is not yet enabled on the Razorpay account
        order = _razorpay_request(
            "POST",
            "/orders",
            {
                "amount": PRO_INR_PAISE,
                "currency": "INR",
                "receipt": f"ts_pro_{int(time.time())}",
            },
        )
        return {
            "provider": "razorpay",
            "mode": "order",
            "key_id": kid,
            "order_id": order["id"],
            "amount": PRO_INR_PAISE,
            "currency": "INR",
        }


def verify_razorpay_payment(
    payment_id: str,
    signature: str,
    subscription_id: str = "",
    order_id: str = "",
    email: str = "",
) -> tuple[str, str]:
    ksec = razorpay_key_secret()
    if not ksec:
        raise RuntimeError("Razorpay is not configured.")
    pay_id = payment_id.strip()
    sub_id = subscription_id.strip()
    ord_id = order_id.strip()
    if sub_id:
        msg = f"{pay_id}|{sub_id}"
    elif ord_id:
        msg = f"{ord_id}|{pay_id}"
    else:
        raise ValueError("Missing Razorpay subscription_id or order_id.")

    expected = hmac.new(ksec.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.strip()):
        raise ValueError("Invalid Razorpay payment signature.")

    resolved_email = email.strip().lower()
    if not resolved_email:
        try:
            pay = _razorpay_request("GET", f"/payments/{urllib.parse.quote(pay_id, safe='')}")
            resolved_email = str(pay.get("email") or "").strip().lower()
        except Exception:
            resolved_email = ""
    return resolved_email or "pro@member", sub_id or ord_id or pay_id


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

    if dodo_configured():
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

    if razorpay_configured():
        pays = _razorpay_request("GET", "/payments?count=50").get("items") or []
        cutoff = int(time.time()) - 32 * 86400
        for p in pays:
            if (
                p.get("status") == "captured"
                and int(p.get("amount", 0)) >= PRO_INR_PAISE
                and int(p.get("created_at", 0)) >= cutoff
                and str(p.get("email", "")).strip().lower() == clean_email
            ):
                return clean_email, str(p.get("id") or "rzp_pro")

    raise ValueError("No active subscription found for that email.")
