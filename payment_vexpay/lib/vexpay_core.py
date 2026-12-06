# Copied from packages/vexpay/plugin-python-core 1.0.0 by packages/vexpay/commerce-core/scripts/copy-core.mjs. Do not edit here: change the core and copy again.
"""VEX Pay store-plugin core for Python plugins (Odoo, ERPNext).

The store-plugin contract (packages/vexpay/commerce-core/contract) as pure functions over plain
dicts shaped like the contract's JSON, plus the few API calls a plugin needs over ``requests``
(bundled with Odoo and Frappe), so a plugin never asks its host to install anything.
Every function passes the same fixtures as the TypeScript and PHP cores.

Stored attempt: {"status": str|None, "reported": str, "closed": bool, "canceled": bool, "followUp": str|None}
Observation:    {"status": str, "underpaid"?: bool, "sessionClosed"?: bool, "cancelReason"?: str}
Decision:       {"apply": bool, "status": str|None, "close": bool, "followUp": str|None, "report": str|None}
"""

from __future__ import annotations

import hashlib
import hmac
import json
import platform
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote

CORE_VERSION = "1.0.0"

# A stored VEX Pay status only moves to the same or a later stage.
STATUS_RANK = {"PENDING": 0, "FAILED": 1, "CANCELED": 1, "UNDERPAID": 2, "COMPLETED": 2, "REVERSED": 3}
_REPORT_RANK = {"none": 0, "pending": 1, "paid": 2, "failed": 2, "refund_pending": 2, "refunded": 3}

MAX_REFERENCE_LENGTH = 64
MAX_SYNC_FAILURES = 8
_FIRST_RETRY_MS = 300_000
_MAX_RETRY_MS = 21_600_000

# Methods VEX Pay can refund through its API, always in full.
REFUNDABLE_METHODS = ("C2P", "COP")

SIGNATURE_HEADER = "VexPay-Signature"
DEFAULT_TOLERANCE_SECONDS = 300

_PREFIX = re.compile(r"^[a-z][a-z0-9]{0,7}_$")
_ATTEMPT_ID = re.compile(r"^[A-Za-z0-9._:-]+$")


def should_apply_status(current: Optional[str], next_status: str) -> bool:
    if not current or current not in STATUS_RANK or next_status not in STATUS_RANK:
        return True
    return STATUS_RANK[next_status] >= STATUS_RANK[current]


def decide_update(stored: Mapping[str, Any], obs: Mapping[str, Any]) -> Dict[str, Any]:
    """Stored attempt + one VEX Pay observation -> what changes."""
    incoming = obs["status"]
    underpaid = obs.get("underpaid") is True
    session_closed = obs.get("sessionClosed") is True
    cancel_reason = obs.get("cancelReason")
    if incoming == "EXPIRED":
        status = "CANCELED"
    elif incoming == "COMPLETED" and underpaid:
        status = "UNDERPAID"
    else:
        status = incoming

    if not should_apply_status(stored.get("status"), status):
        return {"apply": False, "status": stored.get("status"), "close": False, "followUp": None, "report": None}

    closes_now = (
        incoming in ("COMPLETED", "EXPIRED")
        or (incoming in ("FAILED", "CANCELED") and session_closed)
        or (incoming == "CANCELED" and cancel_reason == "expired")
    )
    canceled = stored.get("canceled") is True
    target = {
        "PENDING": None if canceled else "pending",
        "COMPLETED": None if underpaid or canceled else "paid",
        "FAILED": "failed" if session_closed else None,
        "CANCELED": "failed" if cancel_reason == "expired" or session_closed else None,
        "EXPIRED": "failed",
        "REVERSED": "refunded",
    }.get(incoming)

    follow_up = None
    if incoming == "COMPLETED":
        follow_up = "underpaid" if underpaid else ("paid_after_cancel" if canceled else None)

    return {
        "apply": True,
        "status": status,
        "close": closes_now and stored.get("closed") is not True,
        "followUp": follow_up,
        "report": target if target is not None and _can_report(stored.get("reported") or "none", target) else None,
    }


def next_state(stored: Mapping[str, Any], d: Mapping[str, Any], report_ok: bool = True) -> Dict[str, Any]:
    """The stored attempt after a decision; report_ok is False when the platform refused the report."""
    return {
        "status": d["status"] if d["apply"] else stored.get("status"),
        "reported": d["report"] if d["report"] is not None and report_ok else (stored.get("reported") or "none"),
        "closed": stored.get("closed") is True or d["close"] is True,
        "canceled": stored.get("canceled") is True,
        "followUp": d["followUp"] if d["followUp"] is not None else stored.get("followUp"),
    }


def _can_report(current: str, target: str) -> bool:
    if target == "refunded":
        return current in ("paid", "refund_pending")
    if current in ("paid", "failed", "refunded", "refund_pending"):
        return False
    return _REPORT_RANK[target] > _REPORT_RANK.get(current, 0)


def build_reference(prefix: str, attempt_id: str) -> Dict[str, str]:
    """reference = prefix + attempt id, at most 64 characters, never truncated."""
    if not _PREFIX.match(prefix):
        return {"error": "bad_prefix"}
    if not attempt_id or not _ATTEMPT_ID.match(attempt_id):
        return {"error": "bad_attempt_id"}
    reference = prefix + attempt_id
    if len(reference) > MAX_REFERENCE_LENGTH:
        return {"error": "too_long"}
    return {"reference": reference}


def parse_reference(reference: Optional[str], prefixes: Iterable[str]) -> Optional[Dict[str, str]]:
    """The known prefix (longest match) and attempt id of a reference, or None when it isn't ours."""
    if not reference:
        return None
    for prefix in sorted(prefixes, key=len, reverse=True):
        if reference.startswith(prefix):
            attempt_id = reference[len(prefix):]
            if attempt_id and _ATTEMPT_ID.match(attempt_id):
                return {"prefix": prefix, "attemptId": attempt_id}
            return None
    return None


def sync_backoff_ms(failures: int) -> int:
    """Wait before the next try after `failures` failed reports: 5, 10, 20 ... minutes, capped at 6 hours."""
    return min(_FIRST_RETRY_MS * 2 ** max(failures - 1, 0), _MAX_RETRY_MS)


def decide_retry(failures: int, already_alerted: bool) -> Dict[str, Any]:
    """After a failed report: try again later, or stop and alert ops once."""
    if failures < MAX_SYNC_FAILURES:
        return {"retryInMs": sync_backoff_ms(failures), "alert": False}
    return {"retryInMs": None, "alert": not already_alerted}


def decide_refund(r: Mapping[str, Any]) -> Dict[str, Any]:
    """A platform asks for a refund; anything VEX Pay can't do by itself is followed up, never dropped."""
    if r["reported"] == "refund_pending":
        return {"action": "already_in_process"}
    if r["reported"] != "paid":
        return {"action": "reject", "reason": "not_paid"}
    full = r["amount"] is None or abs(float(r["amount"]) - float(r["total"])) < 0.01
    if not full:
        return {"action": "follow_up", "reason": "partial_refund", "report": "refund_pending", "alert": True}
    if r.get("method") not in REFUNDABLE_METHODS:
        return {"action": "follow_up", "reason": "manual_refund", "report": "refund_pending", "alert": True}
    return {"action": "reverse"}


def after_reversal(confirmed: bool) -> Dict[str, str]:
    return {"report": "refunded" if confirmed else "refund_pending"}


def decide_cancel(stored: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """The platform cancels an attempt. Unknown or already canceled: success, no effect."""
    return {"effect": "cancel" if stored is not None and stored.get("canceled") is not True else "none"}


def verify_signature(raw_body: str, header: Optional[str], secret: Optional[str], now: int,
                     tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS) -> bool:
    """``t=<unix>,v1=<hex hmac_sha256(secret, "<t>.<raw body>")>``, as every VEX Pay SDK checks it."""
    if not header or not secret:
        return False
    timestamp: Optional[int] = None
    signatures: List[str] = []
    for part in header.split(","):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key == "t" and value.isdigit():
            timestamp = int(value)
        elif key == "v1":
            signatures.append(value)
    if timestamp is None or not signatures:
        return False
    if tolerance_seconds > 0 and abs(now - timestamp) > tolerance_seconds:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.{raw_body}".encode(), hashlib.sha256).hexdigest()
    ok = False
    for candidate in signatures:
        # Check every candidate, no early exit.
        ok = hmac.compare_digest(expected, candidate) or ok
    return ok


def decide_webhook(raw_body: str, header: Optional[str],
                   lookup: Callable[[str], Optional[Mapping[str, Any]]],
                   prefixes: Iterable[str], now: int,
                   tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS) -> Dict[str, Any]:
    """parse -> our reference? -> known attempt? -> signature -> decide.

    ``lookup(reference)`` returns {"secret": str|None, "stored": {...}, "sessionClosed"?: bool} or None.
    A payment that isn't ours and an unknown attempt get the same 200: VEX Pay doesn't retry it and
    the endpoint reveals nothing.
    """
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return {"http": 400, "outcome": "invalid_json", "body": {"error": "Invalid JSON"}}
    data = parsed.get("data") if isinstance(parsed, dict) else None
    data = data if isinstance(data, dict) else {}
    session = data.get("checkoutSession") if isinstance(data.get("checkoutSession"), dict) else {}
    reference = session.get("reference") if isinstance(session.get("reference"), str) else None

    if parse_reference(reference, prefixes) is None:
        return _ignored()
    attempt = lookup(reference)  # type: ignore[arg-type]
    if attempt is None:
        return _ignored()
    if not verify_signature(raw_body, header, attempt.get("secret"), now, tolerance_seconds):
        return {"http": 401, "outcome": "bad_signature", "body": {"error": "Invalid signature"}}

    observation: Dict[str, Any] = {"status": str(data.get("status", ""))}
    if data.get("underpaid") is True:
        observation["underpaid"] = True
    if isinstance(data.get("cancelReason"), str):
        observation["cancelReason"] = data["cancelReason"]
    if isinstance(attempt.get("sessionClosed"), bool):
        observation["sessionClosed"] = attempt["sessionClosed"]
    return {
        "http": 200,
        "outcome": "applied",
        "body": {"received": True},
        "reference": reference,
        "observation": observation,
        "decision": decide_update(attempt["stored"], observation),
    }


def _ignored() -> Dict[str, Any]:
    return {"http": 200, "outcome": "ignored", "body": {"received": True}}


# --- API client -------------------------------------------------------------------------------

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
_VERSION = re.compile(r"^[0-9A-Za-z.+-]{1,32}$")
_MACHINE_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
_API_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]*$")
DEFAULT_BASE_URL = "https://api.vexpay.app"

# transport(method, url, headers, body) -> (status, headers, body text)
Transport = Callable[[str, str, Dict[str, str], Optional[str]], "tuple[int, Dict[str, str], str]"]


class ApiError(Exception):
    """An error answer from the VEX Pay API, mapped as the official SDKs map it
    (packages/vexpay/sdk-spec/fixtures/error-mapping.json). error_class: invalid_request |
    authentication | not_found | conflict | rate_limit | api | connection."""

    def __init__(self, message: str, status: int, error_class: str, code: Optional[str],
                 doc_url: Optional[str], request_id: Optional[str]):
        super().__init__(message)
        self.message = message
        self.status = status
        self.error_class = error_class
        self.code = code
        self.doc_url = doc_url
        self.request_id = request_id

    @classmethod
    def from_response(cls, status: int, body: Any, request_id: Optional[str]) -> "ApiError":
        if status == 429:
            error_class = "rate_limit"
        elif status == 401:
            error_class = "authentication"
        elif status == 404:
            error_class = "not_found"
        elif status == 409:
            error_class = "conflict"
        elif status >= 500:
            error_class = "api"
        else:
            error_class = "invalid_request"
        doc_url = body.get("docUrl") if isinstance(body, dict) and isinstance(body.get("docUrl"), str) and body["docUrl"] else None
        return cls(_error_message(body, status), status, error_class, _error_code(body), doc_url, request_id)


def _error_code(body: Any) -> Optional[str]:
    if not isinstance(body, dict):
        return None
    code = body.get("code")
    if isinstance(code, str) and _API_CODE.match(code):
        return code
    error = body.get("error")
    return error if isinstance(error, str) and _MACHINE_CODE.match(error) else None


def _error_message(body: Any, status: int) -> str:
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, list):
            return "; ".join(str(part) for part in message)
        if isinstance(message, str) and message:
            return message
        error = body.get("error")
        if isinstance(error, str) and error:
            return error
    if isinstance(body, str) and body:
        return body
    return f"VEX Pay API responded with HTTP {status}"


def assert_app_info(app: Mapping[str, Any]) -> None:
    name, version = app.get("name"), app.get("version")
    if not isinstance(name, str) or not _NAME.match(name) or (version is not None and (not isinstance(version, str) or not _VERSION.match(version))):
        raise ValueError("Invalid platform name or version for the VexPay-Client header.")


def _requests_transport(method: str, url: str, headers: Dict[str, str], body: Optional[str]):
    import requests  # imported here: the contract functions above work without it

    try:
        res = requests.request(method, url, headers=headers, data=body.encode() if body is not None else None, timeout=(10, 30))
    except requests.RequestException as err:
        raise ApiError(f"Could not reach VEX Pay: {err}", 0, "connection", None, None, None) from err
    return res.status_code, {k.lower(): v for k, v in res.headers.items()}, res.text


class Client:
    """The few VEX Pay API calls a store plugin needs. No automatic retries: the plugin's sweep
    re-reads instead, and writes carry an Idempotency-Key."""

    def __init__(self, api_key: str, plugin: str, plugin_version: str, platform_info: Mapping[str, str],
                 base_url: str = DEFAULT_BASE_URL, transport: Optional[Transport] = None):
        if not api_key:
            raise ValueError("A VEX Pay API key is required.")
        if not _NAME.match(plugin) or not _VERSION.match(plugin_version):
            raise ValueError("Invalid plugin name or version for the VexPay-Client header.")
        assert_app_info(platform_info)
        payload: Dict[str, Any] = {"sdk": plugin, "sdkVersion": plugin_version}
        runtime_version = platform.python_version()
        if _VERSION.match(runtime_version):
            payload["runtime"] = "python"
            payload["runtimeVersion"] = runtime_version
        payload["app"] = dict(platform_info)
        self.client_header = json.dumps(payload, separators=(",", ":"))
        version = platform_info.get("version")
        self._user_agent = f"{plugin}/{plugin_version} {platform_info['name']}" + (f"/{version}" if version else "")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport or _requests_transport

    def create_checkout_session(self, params: Mapping[str, Any], idempotency_key: str) -> Dict[str, Any]:
        return self._request("POST", "/v1/checkout/sessions", params, idempotency_key)

    def get_checkout_session(self, session_id: str) -> Dict[str, Any]:
        return self._request("GET", "/v1/checkout/sessions/" + quote(session_id, safe=""))

    def get_payment(self, payment_id: str) -> Dict[str, Any]:
        return self._request("GET", "/v1/payments/" + quote(payment_id, safe=""))

    def reverse_payment(self, payment_id: str, idempotency_key: str) -> Dict[str, Any]:
        return self._request("POST", f"/v1/payments/{quote(payment_id, safe='')}/reverse", {}, idempotency_key)

    def refund_cop_payment(self, payment_id: str, idempotency_key: str) -> Dict[str, Any]:
        return self._request("POST", f"/v1/cop/payments/{quote(payment_id, safe='')}/refund", {}, idempotency_key)

    def create_webhook_endpoint(self, params: Mapping[str, Any], idempotency_key: str) -> Dict[str, Any]:
        """Returns the endpoint, including its signing secret (shown once, on create)."""
        return self._request("POST", "/v1/webhooks", params, idempotency_key)

    def update_webhook_endpoint(self, endpoint_id: str, params: Mapping[str, Any]) -> Dict[str, Any]:
        return self._request("PATCH", "/v1/webhooks/" + quote(endpoint_id, safe=""), params)

    def _request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None,
                 idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        headers = {
            "x-api-key": self._api_key,
            "VexPay-Client": self.client_header,
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }
        payload = None
        if method != "GET":
            headers["Content-Type"] = "application/json"
            payload = json.dumps(dict(body or {}), separators=(",", ":"))
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        status, res_headers, text = self._transport(method, self._base_url + path, headers, payload)
        try:
            parsed: Any = json.loads(text)
        except ValueError:
            parsed = text
        if 200 <= status < 300:
            return parsed if isinstance(parsed, dict) else {}
        lower = {k.lower(): v for k, v in res_headers.items()}
        raise ApiError.from_response(status, parsed, lower.get("x-request-id"))
