import json
import logging

import psycopg2.errors

from odoo import http
from odoo.http import request

from .. import vexpay_odoo
from ..vexpay_odoo import core

_logger = logging.getLogger(__name__)

# Odoo retries a request that hits one of these (another request was updating the same
# transaction, e.g. the customer's status page or the 10-minute re-check): let them through.
RETRYABLE = (psycopg2.errors.LockNotAvailable, psycopg2.errors.SerializationFailure,
             psycopg2.errors.DeadlockDetected)
try:  # Odoo 19+
    from odoo.exceptions import ConcurrencyError
    RETRYABLE += (ConcurrencyError,)
except ImportError:
    pass


def process_webhook(env, raw_body, signature_header, now=None):
    """The whole webhook, outside the HTTP layer: returns (http status, JSON body).

    The shared core decides (not ours / unknown -> 200 with no effect, bad signature -> 401, else
    apply); the transaction then applies the observation through Odoo's own payment flow.
    """
    Tx = env["payment.transaction"].sudo()

    def find(reference):
        return Tx.search([("vexpay_reference", "=", reference), ("provider_code", "=", "vexpay")], limit=1)

    def lookup(reference):
        tx = find(reference)
        if not tx:
            return None
        return {
            "secret": tx.provider_id._vexpay_webhook_secret(tx.vexpay_livemode),
            "stored": vexpay_odoo.stored_attempt(tx._vexpay_fields()),
        }

    def session_closed(reference):
        tx = find(reference)
        try:
            session = tx.provider_id._vexpay_client(tx.vexpay_livemode).get_checkout_session(tx.provider_reference)
        except core.ApiError as err:
            _logger.warning("VEX Pay session read failed for %s (%s); the re-check will settle it.",
                            tx.reference, err.error_class)
            return None
        return session.get("status") in ("expired", "canceled")

    result = vexpay_odoo.handle_webhook(raw_body, signature_header, lookup, now=now, session_closed=session_closed)
    if result["outcome"] == "applied":
        tx = find(result["reference"])
        tx._vexpay_process_update({
            "observation": result["observation"],
            "payment": vexpay_odoo.payment_data(raw_body),
        })
    return result["http"], result["body"]


def webhook_response(env, raw_body, signature_header):
    """``process_webhook`` with the HTTP route's error handling: (http status, JSON body).

    Runs in a savepoint, so an error leaves nothing half-applied (the stored VEX Pay status
    only moves forward: a status written before a failure would make VEX Pay's retry a no-op).
    A concurrency error is raised again for Odoo to retry the request; anything else is a 500
    and VEX Pay sends the event again later.
    """
    try:
        with env.cr.savepoint():
            return process_webhook(env, raw_body, signature_header)
    except RETRYABLE:
        raise
    except Exception:
        _logger.exception("VEX Pay webhook could not be applied; VEX Pay will send it again.")
        return 500, {"error": "Not applied"}


class VexPayController(http.Controller):

    @http.route(vexpay_odoo.WEBHOOK_ROUTE, type="http", auth="public", methods=["POST"], csrf=False,
                save_session=False)
    def vexpay_webhook(self, **_kwargs):
        raw = request.httprequest.get_data(as_text=True)
        header = request.httprequest.headers.get(core.SIGNATURE_HEADER)
        status, body = webhook_response(request.env, raw, header)
        return request.make_response(json.dumps(body), headers=[("Content-Type", "application/json")], status=status)

    @http.route(vexpay_odoo.RETURN_ROUTE, type="http", auth="public", methods=["GET"], csrf=False,
                save_session=False)
    def vexpay_return(self, **_kwargs):
        """The customer comes back from VEX Pay: show Odoo's status page. Never confirms anything;
        the webhook (or the 10-minute re-check) does."""
        return request.redirect("/payment/status")
