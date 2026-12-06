import json
import logging

from odoo import http
from odoo.http import request

from .. import vexpay_odoo
from ..vexpay_odoo import core

_logger = logging.getLogger(__name__)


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


class VexPayController(http.Controller):

    @http.route(vexpay_odoo.WEBHOOK_ROUTE, type="http", auth="public", methods=["POST"], csrf=False,
                save_session=False)
    def vexpay_webhook(self, **_kwargs):
        raw = request.httprequest.get_data(as_text=True)
        header = request.httprequest.headers.get(core.SIGNATURE_HEADER)
        try:
            status, body = process_webhook(request.env, raw, header)
        except Exception:
            _logger.exception("VEX Pay webhook could not be applied; VEX Pay will send it again.")
            status, body = 500, {"error": "Not applied"}
        return request.make_response(json.dumps(body), headers=[("Content-Type", "application/json")], status=status)

    @http.route(vexpay_odoo.RETURN_ROUTE, type="http", auth="public", methods=["GET"], csrf=False,
                save_session=False)
    def vexpay_return(self, **_kwargs):
        """The customer comes back from VEX Pay: show Odoo's status page. Never confirms anything;
        the webhook (or the 10-minute re-check) does."""
        return request.redirect("/payment/status")
