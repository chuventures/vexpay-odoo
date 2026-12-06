"""An in-memory VEX Pay API for the Odoo tests, plugged in as the core client's transport."""

import hashlib
import hmac
import itertools
import json
import re
import time

GOOD_KEYS = ("vx_test_good", "vx_test_good_b", "vx_live_good")


class FakeVexPay:
    def __init__(self):
        self.calls = []
        self.sessions = {}
        self.payments = {}
        self.webhooks = {}
        self.fail = {}  # (method, path regex) -> (status, body)
        self._ids = itertools.count(1)

    def __call__(self, method, url, headers, body):
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        path = "/" + path
        payload = json.loads(body) if body else None
        self.calls.append({"method": method, "path": path, "headers": dict(headers), "body": payload})
        for (m, pattern), answer in self.fail.items():
            if m == method and re.fullmatch(pattern, path):
                return answer[0], {}, json.dumps(answer[1])
        if headers.get("x-api-key") not in GOOD_KEYS:
            return 401, {}, json.dumps({"error": "unauthorized", "message": "Invalid API key"})
        status, answer = self._route(method, path, payload, headers)
        return status, {}, json.dumps(answer)

    def _route(self, method, path, payload, headers):
        if method == "POST" and path == "/v1/checkout/sessions":
            sid = f"cs_{next(self._ids)}"
            self.sessions[sid] = {"id": sid, "status": "open", "paymentId": None,
                                  "url": f"https://pay.vexpay.app/pay/{sid}?lang=es", "key": headers["x-api-key"], **payload}
            return 201, self.sessions[sid]
        m = re.fullmatch(r"/v1/checkout/sessions/([^/]+)", path)
        if method == "GET" and m:
            session = self.sessions.get(m.group(1))
            return (200, session) if session else (404, {"error": "not_found", "message": "Checkout session not found"})
        m = re.fullmatch(r"/v1/payments/([^/]+)", path)
        if method == "GET" and m:
            payment = self.payments.get(m.group(1))
            return (200, payment) if payment else (404, {"error": "not_found"})
        m = re.fullmatch(r"/v1/payments/([^/]+)/reverse", path)
        if method == "POST" and m:
            payment = self.payments.setdefault(m.group(1), {"paymentId": m.group(1)})
            payment["status"] = "REVERSED"
            return 200, payment
        if method == "POST" and path == "/v1/webhooks":
            wid = f"we_{next(self._ids)}"
            self.webhooks[wid] = {"id": wid, "secret": f"whsec_{wid}", "key": headers["x-api-key"], **payload}
            return 201, self.webhooks[wid]
        m = re.fullmatch(r"/v1/webhooks/([^/]+)", path)
        if method == "PATCH" and m:
            hook = self.webhooks.get(m.group(1))
            if not hook:
                return 404, {"error": "not_found"}
            hook.update(payload)
            return 200, {k: v for k, v in hook.items() if k != "secret"}
        return 404, {"error": "not_found"}

    # --- helpers for tests ---

    def pay(self, session_id, status="COMPLETED", method="C2P", **extra):
        """The buyer pays: the session is paid and a payment exists; returns the payment."""
        pid = f"00000000-0000-4000-8000-{next(self._ids):012d}"
        payment = {"paymentId": pid, "status": status, "method": method, **extra}
        self.payments[pid] = payment
        session = self.sessions[session_id]
        session["paymentId"] = pid
        session["status"] = "paid" if status in ("COMPLETED", "REVERSED") else "processing"
        return payment

    def calls_to(self, method, pattern):
        return [c for c in self.calls if c["method"] == method and re.fullmatch(pattern, c["path"])]


def signed(event, secret, now=None):
    """(raw body, VexPay-Signature header) as VEX Pay sends them."""
    raw = json.dumps(event, separators=(",", ":"))
    t = int(time.time()) if now is None else now
    sig = hmac.new(secret.encode(), f"{t}.{raw}".encode(), hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"


def payment_event(name, reference, session_id, payment):
    return {
        "event": name,
        "data": {**payment, "livemode": False,
                 "checkoutSession": {"id": session_id, "reference": reference, "metadata": {}}},
        "timestamp": "2026-12-05T12:00:00.000Z",
    }
