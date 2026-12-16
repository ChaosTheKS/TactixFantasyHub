"""Payments: gateway adapters, subscriptions and payment-error collection.

Gateways
  sandbox  Default. Accepts only well-known TEST card numbers and rejects anything else
           without storing it, so no real card data ever reaches this server.
  stripe   Hosted Checkout (card details are typed on Stripe's page, never here) plus a
           signed webhook. Written against Stripe's documented REST API; it has not been
           run against a live Stripe account, so test it in Stripe test mode first.

Every failure, from either gateway, is stored in `payment_errors` and shown inside the
user's page in the admin User management section.
"""
import hashlib
import hmac
import json
import re
import secrets
import time

from . import config, db

TEST_CARDS = {
    "4242424242424242": None,
    "4000000000000002": ("card_declined", "The card was declined by the issuer."),
    "4000000000009995": ("insufficient_funds", "The card has insufficient funds."),
    "4000000000000069": ("expired_card", "The card has expired."),
    "4000000000000127": ("incorrect_cvc", "The card's security code is incorrect."),
    "4000000000000119": ("processing_error", "The payment processor had an error. Please try again."),
}

INTERVAL_SECONDS = {"month": 30 * 86400, "year": 365 * 86400}
CURRENCY_SYMBOL = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


class GatewayError(Exception):
    def __init__(self, code, message, detail=""):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail


def fmt_price(minor, currency):
    sym = CURRENCY_SYMBOL.get(currency, currency + " ")
    major = minor / 100.0
    return f"{sym}{major:,.0f}" if major == int(major) else f"{sym}{major:,.2f}"


# ----------------------------------------------------------------------------- sandbox

class SandboxGateway:
    name = "sandbox"

    def charge(self, card_number, exp, cvc, amount_minor, currency):
        digits = re.sub(r"\D", "", card_number or "")
        if digits not in TEST_CARDS:
            raise GatewayError("non_test_card",
                               "Sandbox mode only accepts test cards (for example 4242 4242 4242 4242). "
                               "Never enter a real card here.")
        m = re.match(r"^\s*(\d{1,2})\s*/\s*(\d{2}|\d{4})\s*$", exp or "")
        if not m:
            raise GatewayError("invalid_expiry", "Expiry must look like MM/YY.")
        mm, yy = int(m.group(1)), int(m.group(2))
        yy = yy + 2000 if yy < 100 else yy
        now = time.gmtime()
        if not 1 <= mm <= 12 or (yy, mm) < (now.tm_year, now.tm_mon):
            raise GatewayError("expired_card", "The card has expired.")
        if not re.match(r"^\d{3,4}$", cvc or ""):
            raise GatewayError("incorrect_cvc", "Enter the 3 or 4 digit security code.")
        outcome = TEST_CARDS[digits]
        if outcome:
            raise GatewayError(outcome[0], outcome[1], f"test card ending {digits[-4:]}")
        return "sbx_" + secrets.token_hex(8)


def get_gateway(name=None):
    name = name or config.PAYMENT_GATEWAY
    if name == "sandbox":
        return SandboxGateway()
    raise ValueError("Use the Stripe functions directly for the stripe gateway")


# ----------------------------------------------------------------------------- errors

def record_error(conn, user_id, payment_id, gateway, code, message, detail=""):
    eid = db.ex(conn, "INSERT INTO payment_errors(user_id, payment_id, gateway, code, message, detail, created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                (user_id, payment_id, gateway, code, message[:500], detail[:1000], time.time()))
    return eid


# ----------------------------------------------------------------------------- subscriptions

def free_tier(conn):
    return db.q1(conn, "SELECT * FROM tiers WHERE code='free'")


def expire_subscriptions(conn, user_id=None):
    now = time.time()
    sql = "UPDATE subscriptions SET status='expired' WHERE status IN ('active','canceled') AND current_period_end < ?"
    args = [now]
    if user_id is not None:
        sql += " AND user_id=?"
        args.append(user_id)
    conn.execute(sql, args)


def active_subscription(conn, user_id):
    expire_subscriptions(conn, user_id)
    return db.q1(conn, "SELECT * FROM subscriptions WHERE user_id=? AND status IN ('active','canceled') "
                       "ORDER BY current_period_end DESC LIMIT 1", (user_id,))


def user_tier(conn, user_id):
    sub = active_subscription(conn, user_id)
    if sub:
        t = db.q1(conn, "SELECT * FROM tiers WHERE id=?", (sub["tier_id"],))
        if t:
            return t
    return free_tier(conn)


def activate_subscription(conn, user_id, tier, gateway, ref):
    now = time.time()
    length = INTERVAL_SECONDS.get(tier["interval"], INTERVAL_SECONDS["month"])
    cur = active_subscription(conn, user_id)
    if cur and cur["tier_id"] == tier["id"]:
        start_from = max(now, cur["current_period_end"])   # renewal extends the period
        conn.execute("UPDATE subscriptions SET current_period_end=?, status='active', gateway_ref=? WHERE id=?",
                     (start_from + length, ref, cur["id"]))
        return cur["id"]
    if cur:
        conn.execute("UPDATE subscriptions SET status='expired' WHERE id=?", (cur["id"],))
    return db.ex(conn, "INSERT INTO subscriptions(user_id, tier_id, status, started_at, current_period_end, gateway, gateway_ref) "
                       "VALUES (?,?,?,?,?,?,?)", (user_id, tier["id"], "active", now, now + length, gateway, ref))


def cancel_subscription(conn, user_id):
    sub = active_subscription(conn, user_id)
    if sub:
        conn.execute("UPDATE subscriptions SET status='canceled' WHERE id=?", (sub["id"],))
    return sub


def purchase_sandbox(conn, user_id, tier, card_number, exp, cvc):
    """Run a sandbox purchase. Returns dict(ok, payment_id, message)."""
    pid = db.ex(conn, "INSERT INTO payments(user_id, tier_id, amount_minor, currency, status, gateway, created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                (user_id, tier["id"], tier["price_minor"], tier["currency"], "pending", "sandbox", time.time()))
    conn.commit()
    gw = get_gateway("sandbox")
    try:
        ref = gw.charge(card_number, exp, cvc, tier["price_minor"], tier["currency"])
    except GatewayError as e:
        conn.execute("UPDATE payments SET status='failed' WHERE id=?", (pid,))
        record_error(conn, user_id, pid, "sandbox", e.code, e.message, e.detail)
        conn.commit()
        return {"ok": False, "payment_id": pid, "message": e.message}
    except Exception as e:  # unexpected: keep the detail for support, show a generic message
        conn.execute("UPDATE payments SET status='failed' WHERE id=?", (pid,))
        record_error(conn, user_id, pid, "sandbox", "internal_error", "Unexpected error while charging.", repr(e))
        conn.commit()
        return {"ok": False, "payment_id": pid,
                "message": f"Something went wrong on our side. Quote reference P{pid} to support."}
    conn.execute("UPDATE payments SET status='succeeded', gateway_ref=? WHERE id=?", (ref, pid))
    activate_subscription(conn, user_id, tier, "sandbox", ref)
    conn.commit()
    return {"ok": True, "payment_id": pid, "message": "Payment received. Your plan is active."}


# ----------------------------------------------------------------------------- stripe

def stripe_create_checkout(conn, user, tier, success_url, cancel_url):
    """Create a Stripe Checkout Session (subscription mode) and return its URL."""
    import requests
    if not config.STRIPE_SECRET_KEY:
        raise GatewayError("config_missing", "Stripe is not configured (STRIPE_SECRET_KEY).")
    data = {
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "customer_email": user["email"],
        "client_reference_id": str(user["id"]),
        "metadata[user_id]": str(user["id"]),
        "metadata[tier_id]": str(tier["id"]),
        "subscription_data[metadata][user_id]": str(user["id"]),
        "subscription_data[metadata][tier_id]": str(tier["id"]),
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": tier["currency"].lower(),
        "line_items[0][price_data][unit_amount]": str(tier["price_minor"]),
        "line_items[0][price_data][recurring][interval]": tier["interval"],
        "line_items[0][price_data][product_data][name]": tier["name"],
    }
    try:
        resp = requests.post("https://api.stripe.com/v1/checkout/sessions", data=data,
                             auth=(config.STRIPE_SECRET_KEY, ""), timeout=20)
        body = resp.json()
    except Exception as e:
        record_error(conn, user["id"], None, "stripe", "network_error", "Could not reach Stripe.", repr(e))
        conn.commit()
        raise GatewayError("network_error", "We could not reach the payment provider. Please try again.")
    if resp.status_code >= 400:
        err = body.get("error", {})
        record_error(conn, user["id"], None, "stripe", err.get("code") or "api_error",
                     err.get("message", "Stripe rejected the request.")[:300], json.dumps(err)[:900])
        conn.commit()
        raise GatewayError(err.get("code") or "api_error", "The payment provider rejected the request.")
    return body["url"]


def verify_stripe_signature(payload, header, secret, tolerance=300, now=None):
    """Check a Stripe-Signature header: t=<ts>,v1=<hmac_sha256(secret, f'{t}.{payload}')>."""
    if not header or not secret:
        return False
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    ts = parts.get("t")
    sigs = [v for k, v in (p.split("=", 1) for p in header.split(",") if "=" in p) if k == "v1"]
    if not ts or not sigs:
        return False
    try:
        age = abs((now or time.time()) - int(ts))
    except ValueError:
        return False
    if age > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def handle_stripe_event(conn, event):
    """Apply a verified Stripe event. Returns a short status string."""
    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object", {})
    meta = obj.get("metadata") or {}
    uid = int(meta["user_id"]) if str(meta.get("user_id", "")).isdigit() else None
    if uid is None:
        email = obj.get("customer_email") or (obj.get("customer_details") or {}).get("email")
        row = db.q1(conn, "SELECT id FROM users WHERE lower(email)=lower(?)", (email or "",))
        uid = row["id"] if row else None
    if etype == "checkout.session.completed" and uid:
        tier = db.q1(conn, "SELECT * FROM tiers WHERE id=?", (int(meta.get("tier_id", 0)),))
        ref = event.get("id")
        if tier and not db.q1(conn, "SELECT 1 FROM payments WHERE gateway='stripe' AND gateway_ref=?", (ref,)):
            db.ex(conn, "INSERT INTO payments(user_id, tier_id, amount_minor, currency, status, gateway, gateway_ref, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                  (uid, tier["id"], obj.get("amount_total") or tier["price_minor"], tier["currency"], "succeeded",
                   "stripe", ref, time.time()))
            activate_subscription(conn, uid, tier, "stripe", ref)
        conn.commit()
        return "subscription activated"
    if etype in ("invoice.payment_failed", "payment_intent.payment_failed"):
        err = obj.get("last_payment_error") or {}
        code = err.get("decline_code") or err.get("code") or etype
        msg = err.get("message") or "Payment failed."
        record_error(conn, uid, None, "stripe", code, msg, json.dumps({"event": event.get("id"), "type": etype})[:900])
        conn.commit()
        return "error recorded"
    if etype == "customer.subscription.deleted" and uid:
        conn.execute("UPDATE subscriptions SET status='expired' WHERE user_id=? AND status IN ('active','canceled')", (uid,))
        conn.commit()
        return "subscription ended"
    return "ignored"
