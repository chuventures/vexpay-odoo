"""The Odoo side of the VEX Pay store-plugin contract, without Odoo.

Everything VEX Pay decides (status order, signature check, references, refunds) comes from the
shared core in ``lib/vexpay_core.py`` (a copy of packages/vexpay/plugin-python-core; never edit it
here). This file only turns Odoo values into the core's inputs and the core's decisions into what
the Odoo transaction does (design D4). It imports nothing from Odoo, so pytest checks it on its own,
contract fixtures included.
"""

from __future__ import annotations

import ipaddress
import re
import time
from typing import Any, Callable, Dict, Iterable, Mapping, Optional
from urllib.parse import parse_qsl, urlsplit, urlunsplit

try:  # inside Odoo
    from .lib import vexpay_core as core
except ImportError:  # pure-Python tests load this file next to its core copy
    import vexpay_core as core  # type: ignore[no-redef]

PROVIDER_CODE = "vexpay"
PLUGIN = "vexpay-odoo"
PLUGIN_VERSION = "1.0.1"
PREFIX = "odoo_"
SUPPORTED_CURRENCIES = ("USD", "VES")
WEBHOOK_EVENTS = ["payment.pending", "payment.completed", "payment.failed", "payment.canceled", "payment.reversed"]
WEBHOOK_ROUTE = "/payment/vexpay/webhook"
RETURN_ROUTE = "/payment/vexpay/return"
# The sweep (design D5): pending transactions quiet this long are re-read, this many per run.
QUIET_MINUTES = 10
SWEEP_BATCH = 50
# A session id no tenant has: reading it answers 404 with a good key and 401 with a bad one.
KEY_CHECK_SESSION_ID = "cs_vexpay_odoo_key_check"

_NOT_IN_ATTEMPT_ID = re.compile(r"[^A-Za-z0-9._:-]")
_APP_VERSION_CHARS = re.compile(r"[^0-9A-Za-z.+-]")


class ReferenceError_(ValueError):
    """The VEX Pay reference can't be built (too long or invalid); never truncated."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --- identification ---------------------------------------------------------------------------

def odoo_app_info(odoo_version: str) -> Dict[str, str]:
    """``app`` part of the VexPay-Client header. Odoo SaaS versions look like ``saas~18.4``."""
    version = _APP_VERSION_CHARS.sub("-", str(odoo_version or ""))[:32] or "unknown"
    return {"name": "odoo", "version": version}


def get_param(env, key, default=""):
    """A system parameter as text. Odoo 20 renamed get_param to get_str."""
    params = env["ir.config_parameter"].sudo()
    getter = getattr(params, "get_str", None) or params.get_param
    return getter(key) or default


def set_param(env, key, value):
    """Sets a system parameter (tests). Odoo 20 renamed set_param to set_str."""
    params = env["ir.config_parameter"].sudo()
    (getattr(params, "set_str", None) or params.set_param)(key, value)


def make_client(api_key: str, odoo_version: str, base_url: str = core.DEFAULT_BASE_URL,
                transport: Optional[core.Transport] = None) -> core.Client:
    return core.Client(api_key, PLUGIN, PLUGIN_VERSION, odoo_app_info(odoo_version),
                       base_url=base_url or core.DEFAULT_BASE_URL, transport=transport)


def validate_key(client: core.Client) -> bool:
    """True when VEX Pay accepts the key. Raises ``core.ApiError`` when VEX Pay can't be asked."""
    try:
        client.get_checkout_session(KEY_CHECK_SESSION_ID)
        return True
    except core.ApiError as err:
        if err.error_class == "not_found":
            return True
        if err.error_class == "authentication" or err.status == 403:
            return False
        raise


# --- references -------------------------------------------------------------------------------

def database_tag(db_uuid: str) -> str:
    """First 8 hex characters of the database uuid: two databases on one tenant never mix."""
    tag = re.sub(r"[^0-9a-f]", "", str(db_uuid or "").lower())[:8]
    if len(tag) < 8:
        raise ReferenceError_("bad_database_uuid")
    return tag


def reference_for(db_uuid: str, tx_reference: str) -> str:
    """``odoo_<db tag>_<Odoo transaction reference>`` through the core's ``build_reference``.

    Odoo references can hold characters a VEX Pay reference can't (``INV/2026/00012-1``,
    ``S00012,S00013``); those become ``.``. Too long is an error, never a truncation.
    """
    attempt_id = database_tag(db_uuid) + "_" + _NOT_IN_ATTEMPT_ID.sub(".", str(tx_reference or ""))
    built = core.build_reference(PREFIX, attempt_id)
    if "error" in built:
        raise ReferenceError_(built["error"])
    return built["reference"]


def checkout_params(*, reference: str, amount: float, currency: str, description: str,
                    return_url: str, odoo_reference: str) -> Dict[str, Any]:
    """Checkout session body. A VES amount is charged as exactly that many bolívares."""
    currency = (currency or "").upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise ValueError(f"unsupported currency {currency}")
    params: Dict[str, Any] = {
        "reference": reference,
        "description": (description or "")[:200] or reference,
        "metadata": {"odoo_reference": str(odoo_reference)[:200]},
    }
    params["amountVes" if currency == "VES" else "amountUsd"] = round(float(amount), 2)
    if is_public_url(return_url) or _is_localhost(return_url):
        # VEX Pay takes https (http://localhost for test tenants); anything else is dropped,
        # the buyer then stays on VEX Pay's own success page.
        if return_url.startswith("https://") or _is_localhost(return_url):
            params["successUrl"] = return_url
            params["cancelUrl"] = return_url
    return params


def redirect_form_values(session_url: str) -> Dict[str, Any]:
    """Odoo's redirect form submits with GET, which drops the action's query: pass it as inputs."""
    parts = urlsplit(session_url)
    return {
        "api_url": urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")),
        "url_params": dict(parse_qsl(parts.query)),
    }


# --- base URL ---------------------------------------------------------------------------------

def _is_localhost(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


def is_public_url(url: str) -> bool:
    """True when VEX Pay can deliver webhooks there: http(s), a real host, not local or private."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return False
    if _is_localhost(url) or host.endswith((".local", ".internal", ".lan", ".test", ".example")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified)


def webhook_url(base_url: str) -> str:
    return (base_url or "").rstrip("/") + WEBHOOK_ROUTE


# --- stored state <-> transaction -------------------------------------------------------------

def stored_attempt(tx: Mapping[str, Any]) -> Dict[str, Any]:
    """The contract's stored attempt from the transaction's VEX Pay fields.

    ``vexpay_canceled`` is set when Odoo canceled the transaction before VEX Pay settled it, so a
    payment that completes afterwards is flagged instead of marking the transaction done.
    """
    return {
        "status": tx.get("vexpay_status") or None,
        "reported": tx.get("vexpay_reported") or "none",
        "closed": bool(tx.get("vexpay_closed")),
        "canceled": bool(tx.get("vexpay_canceled")),
        "followUp": tx.get("vexpay_follow_up") or None,
    }


def stored_fields(state: Mapping[str, Any]) -> Dict[str, Any]:
    """Transaction field values for a stored attempt (inverse of ``stored_attempt``)."""
    return {
        "vexpay_status": state.get("status") or False,
        "vexpay_reported": state.get("reported") or "none",
        "vexpay_closed": bool(state.get("closed")),
        "vexpay_canceled": bool(state.get("canceled")),
        "vexpay_follow_up": state.get("followUp") or False,
    }


def odoo_action(decision: Mapping[str, Any]) -> Optional[str]:
    """What the Odoo transaction does for a core decision (design D4).

    ``done`` -> ``_set_done``; ``pending`` -> ``_set_pending``; ``canceled`` -> ``_set_canceled``;
    ``error`` -> ``_set_error`` (underpaid: the amount received goes in the message);
    ``refunded`` -> the payment was reversed in VEX Pay; ``paid_after_cancel`` -> paid on a
    canceled attempt, for the accountant to look at; None -> nothing visible changes.
    """
    if not decision.get("apply"):
        return None
    if decision.get("followUp") == "underpaid":
        return "error"
    if decision.get("followUp") == "paid_after_cancel":
        return "paid_after_cancel"
    return {"paid": "done", "pending": "pending", "failed": "canceled", "refunded": "refunded"}.get(decision.get("report"))


def plan_update(tx: Mapping[str, Any], observation: Mapping[str, Any], report_ok: bool = True) -> Dict[str, Any]:
    """Stored transaction fields + one observation -> {decision, action, fields to write}.

    ``report_ok`` is False when Odoo refused the state change (the transaction's state didn't
    allow it), so the report isn't recorded as made.
    """
    stored = stored_attempt(tx)
    decision = core.decide_update(stored, observation)
    return {
        "decision": decision,
        "action": odoo_action(decision),
        "fields": stored_fields(core.next_state(stored, decision, report_ok)) if decision["apply"] else {},
    }


def received_amount(data: Mapping[str, Any]) -> Optional[str]:
    """``"9.50 USDT"`` from a payment (webhook data or GET /v1/payments/:id), when it says so."""
    amount = data.get("amount")
    currency = data.get("currency")
    if amount not in (None, "") and currency:
        return f"{amount} {currency}"
    if data.get("usdAmount") not in (None, ""):
        return f"{float(data['usdAmount']):.2f} USD"
    return None


# --- webhook ----------------------------------------------------------------------------------

def handle_webhook(raw_body: str, header: Optional[str],
                   lookup: Callable[[str], Optional[Mapping[str, Any]]],
                   now: Optional[int] = None,
                   prefixes: Iterable[str] = (PREFIX,),
                   session_closed: Optional[Callable[[str], Optional[bool]]] = None,
                   tolerance_seconds: int = core.DEFAULT_TOLERANCE_SECONDS) -> Dict[str, Any]:
    """The webhook controller's whole decision, on the shared core.

    ``lookup(reference)`` gives the transaction's secret and stored attempt (no API call before
    the signature is checked). A failed or canceled payment only cancels the Odoo transaction once
    the checkout session can take no more payments: when the lookup doesn't know, and the
    signature is good, ``session_closed(reference)`` asks VEX Pay and the core decides again.
    """
    result = core.decide_webhook(raw_body, header, lookup, prefixes,
                                 int(time.time()) if now is None else now, tolerance_seconds)
    if result["outcome"] != "applied" or session_closed is None:
        return result
    observation = dict(result["observation"])
    if observation["status"] in ("FAILED", "CANCELED") and "sessionClosed" not in observation:
        closed = session_closed(result["reference"])
        if closed is not None:
            observation["sessionClosed"] = closed
            attempt = lookup(result["reference"]) or {}
            result = dict(result, observation=observation,
                          decision=core.decide_update(attempt.get("stored") or {}, observation))
    return result


def payment_data(raw_body: str) -> Dict[str, Any]:
    """The ``data`` object of a VEX Pay event (already parsed once by the core)."""
    import json

    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return {}
    data = parsed.get("data") if isinstance(parsed, dict) else None
    return data if isinstance(data, dict) else {}


# --- sweep ------------------------------------------------------------------------------------

def observation_from_session(session: Mapping[str, Any],
                             get_payment: Callable[[str], Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the sweep learned from re-reading a checkout session (and its payment), or None.

    Returns {"observation": ..., "payment": payment or {}} so the caller can store the payment id,
    method and amount received.
    """
    status = session.get("status")
    payment_id = session.get("paymentId")
    if status == "paid" and payment_id:
        payment = dict(get_payment(payment_id))
        if payment.get("status") == "REVERSED":
            return {"observation": {"status": "REVERSED"}, "payment": payment}
        obs: Dict[str, Any] = {"status": "COMPLETED"}
        if payment.get("underpaid") is True or payment.get("failureCode") == "UNDERPAID":
            obs["underpaid"] = True
        return {"observation": obs, "payment": payment}
    if status in ("expired", "canceled"):
        return {"observation": {"status": "EXPIRED", "sessionClosed": True}, "payment": {}}
    if status == "processing" and payment_id:
        payment = dict(get_payment(payment_id))
        return {"observation": {"status": "PENDING"}, "payment": payment}
    return None


# --- refunds ----------------------------------------------------------------------------------

def refund_plan(tx: Mapping[str, Any], amount_to_refund: Optional[float]) -> Dict[str, Any]:
    """The core's refund decision for a done Odoo transaction (full refunds only)."""
    return core.decide_refund({
        "reported": tx.get("vexpay_reported") or "none",
        "amount": amount_to_refund,
        "total": float(tx.get("amount") or 0),
        "method": tx.get("vexpay_method") or None,
    })


def reverse(client: core.Client, payment_id: str, method: str) -> bool:
    """Reverses a payment in VEX Pay; True when the reversal is already confirmed."""
    if method == "COP":
        res = client.refund_cop_payment(payment_id, f"vexpay-odoo-refund-{payment_id}")
        return core.after_reversal(res.get("status") == "refunded")["report"] == "refunded"
    client.reverse_payment(payment_id, f"vexpay-odoo-reverse-{payment_id}")
    return core.after_reversal(True)["report"] == "refunded"
