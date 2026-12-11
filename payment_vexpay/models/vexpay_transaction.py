"""The VEX Pay side of ``payment.transaction`` that is the same on every Odoo version.

Odoo's own entry points (rendering values, the notification hooks, the refund request) have
different names per version and live in ``payment_transaction.py`` of each version shell; they
all end up in ``_vexpay_create_session``, ``_vexpay_apply`` and ``_vexpay_refund`` here.
"""

import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from .. import vexpay_odoo
from ..vexpay_odoo import core

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    vexpay_reference = fields.Char(string="VEX Pay reference", readonly=True, copy=False, index="btree_not_null")
    vexpay_session_url = fields.Char(readonly=True, copy=False)
    vexpay_livemode = fields.Boolean(readonly=True, copy=False)
    vexpay_payment_id = fields.Char(string="VEX Pay payment", readonly=True, copy=False)
    vexpay_method = fields.Char(readonly=True, copy=False)
    # The contract's stored attempt (packages/vexpay/commerce-core/contract): status only moves forward.
    vexpay_status = fields.Char(readonly=True, copy=False)
    vexpay_reported = fields.Selection(
        [("none", "None"), ("pending", "Pending"), ("paid", "Paid"), ("failed", "Failed"),
         ("refund_pending", "Refund pending"), ("refunded", "Refunded")],
        default="none", readonly=True, copy=False)
    vexpay_closed = fields.Boolean(readonly=True, copy=False)
    vexpay_canceled = fields.Boolean(readonly=True, copy=False)
    vexpay_follow_up = fields.Char(readonly=True, copy=False)
    vexpay_last_check = fields.Datetime(readonly=True, copy=False)
    vexpay_last_error = fields.Char(readonly=True, copy=False)

    def _vexpay_w(self):
        """For this module's own writes. Odoo 20 refuses transaction writes outside its processing
        unless the caller says they are safe to replay; each write here is (the checkout session
        is created with the reference as idempotency key, the reversal with the payment id).
        Odoo 18 and 19 ignore the flag."""
        return self.with_context(payment_safe_write=True)

    # === SESSION === #

    def _vexpay_create_session(self):
        """Creates the VEX Pay checkout session; returns the redirect form values."""
        self.ensure_one()
        provider = self.provider_id
        if self.currency_id.name not in vexpay_odoo.SUPPORTED_CURRENCIES:
            raise ValidationError(_("VEX Pay takes payments in USD or VES only."))
        db_uuid = vexpay_odoo.get_param(self.env, "database.uuid")
        try:
            reference = vexpay_odoo.reference_for(db_uuid, self.reference)
        except vexpay_odoo.ReferenceError_ as err:
            raise ValidationError(_(
                "This payment's reference (%(ref)s) is too long for VEX Pay. Pay fewer documents at once.",
                ref=self.reference)) from None
        live = provider._vexpay_is_live()
        params = vexpay_odoo.checkout_params(
            reference=reference,
            amount=self.amount,
            currency=self.currency_id.name,
            description=self.reference,
            return_url=provider.get_base_url().rstrip("/") + vexpay_odoo.RETURN_ROUTE,
            odoo_reference=self.reference,
        )
        session = provider._vexpay_client(live).create_checkout_session(params, reference)
        self._vexpay_w().write({
            "vexpay_reference": reference,
            "vexpay_livemode": live,
            "provider_reference": session.get("id"),
            "vexpay_session_url": session.get("url"),
        })
        return vexpay_odoo.redirect_form_values(session["url"])

    # === UPDATES === #

    def _vexpay_lock(self):
        self.env.cr.execute("SELECT id FROM payment_transaction WHERE id = %s FOR UPDATE", [self.id])
        self.invalidate_recordset()

    def _vexpay_fields(self):
        return {name: self[name] for name in (
            "vexpay_status", "vexpay_reported", "vexpay_closed", "vexpay_canceled", "vexpay_follow_up")}

    def _vexpay_apply(self, update):
        """Applies one VEX Pay observation through the shared core, then moves the Odoo state.

        ``update``: {"observation": {...}, "payment": {...}} from the webhook or the sweep.
        """
        self.ensure_one()
        self._vexpay_lock()
        observation = update["observation"]
        payment = update.get("payment") or {}
        if self.state == "cancel" and not self.vexpay_canceled and self.vexpay_status in (False, "PENDING"):
            # Odoo canceled it first: a payment that lands now is flagged, not marked done.
            self.vexpay_canceled = True
        plan = vexpay_odoo.plan_update(self._vexpay_fields(), observation)
        decision = plan["decision"]
        if not decision["apply"]:
            _logger.info("VEX Pay: %s for %s changes nothing (stored %s).",
                         observation.get("status"), self.reference, self.vexpay_status)
            return False

        values = dict(plan["fields"])
        if payment.get("paymentId"):
            values["vexpay_payment_id"] = payment["paymentId"]
        if payment.get("method"):
            values["vexpay_method"] = payment["method"]
        values["vexpay_last_error"] = False
        self.write(values)

        action = plan["action"]
        if action == "done":
            self._set_done()
        elif action == "pending":
            self._set_pending()
        elif action == "canceled":
            self._set_canceled(state_message=_("The payment was not completed in VEX Pay."))
        elif action == "error":
            received = vexpay_odoo.received_amount(payment)
            self._set_error(
                _("VEX Pay received less than the amount due (received %s). The invoice stays unpaid.", received)
                if received else _("VEX Pay received less than the amount due. The invoice stays unpaid."))
        elif action == "paid_after_cancel":
            _logger.warning("VEX Pay: transaction %s was paid after it was canceled in Odoo.", self.reference)
            self.state_message = _("Paid in VEX Pay after this transaction was canceled. Check it before refunding the customer.")
        elif action == "refunded":
            if not self.child_transaction_ids.filtered(lambda t: t.operation == "refund" and t.state == "done"):
                _logger.warning("VEX Pay: payment of %s was reversed in VEX Pay; record the refund in Odoo.", self.reference)
        return True

    # === SWEEP (design D5) === #

    @api.model
    def _cron_vexpay_sync(self, limit=vexpay_odoo.SWEEP_BATCH):
        """Re-reads pending VEX Pay transactions quiet for 10 minutes; one failure never stops the batch."""
        quiet = fields.Datetime.now() - timedelta(minutes=vexpay_odoo.QUIET_MINUTES)
        txs = self.sudo().search([
            ("provider_code", "=", "vexpay"),
            ("state", "in", ("draft", "pending")),
            ("vexpay_closed", "=", False),
            ("provider_reference", "!=", False),
            ("write_date", "<", quiet),
            "|", ("vexpay_last_check", "=", False), ("vexpay_last_check", "<", quiet),
        ], order="vexpay_last_check asc, id asc", limit=limit)
        moved = 0
        for tx in txs:
            try:
                with self.env.cr.savepoint():
                    if tx._vexpay_sync():
                        moved += 1
                    tx._vexpay_w().vexpay_last_check = fields.Datetime.now()
            except Exception as err:  # one bad record must not stop the batch
                _logger.warning("VEX Pay re-check failed for transaction %s: %s", tx.reference, err)
                tx._vexpay_w().write({
                    "vexpay_last_check": fields.Datetime.now(),
                    "vexpay_last_error": str(getattr(err, "error_class", "") or type(err).__name__)[:200],
                })
        return moved

    def _vexpay_sync(self):
        """Reads the session (and its payment) from VEX Pay and applies it like a webhook."""
        self.ensure_one()
        client = self.provider_id._vexpay_client(self.vexpay_livemode)
        session = client.get_checkout_session(self.provider_reference)
        update = vexpay_odoo.observation_from_session(session, client.get_payment)
        if not update:
            return False
        if update["payment"].get("paymentId") is None and session.get("paymentId"):
            update["payment"]["paymentId"] = session["paymentId"]
        return self._vexpay_process_update(update)

    # === REFUNDS (design D6) === #

    def _vexpay_check_refundable(self, amount_to_refund=None):
        """Raises a user error when VEX Pay can't reverse this payment; nothing is reversed then."""
        self.ensure_one()
        plan = vexpay_odoo.refund_plan(self._vexpay_refund_source_values(), amount_to_refund)
        if plan["action"] == "reverse":
            return plan
        if plan["action"] == "already_in_process":
            raise UserError(_("A refund of this payment is already in process in VEX Pay."))
        if plan["action"] == "reject":
            raise UserError(_("Only paid VEX Pay payments can be refunded."))
        reason = plan.get("reason")
        if reason == "partial_refund":
            raise UserError(_("VEX Pay refunds the full payment only."))
        raise UserError(_(
            "VEX Pay can't reverse this payment automatically. Make the refund to your customer "
            "by hand and record it in Odoo."))

    def _vexpay_refund_source_values(self):
        return {
            "vexpay_reported": self.vexpay_reported,
            "amount": self.amount,
            "vexpay_method": self.vexpay_method,
        }

    def _vexpay_reverse(self, refund_tx):
        """Reverses the source payment in VEX Pay and settles the Odoo refund transaction."""
        self.ensure_one()
        self._vexpay_lock()
        self._vexpay_check_refundable()
        self = self._vexpay_w()  # noqa: PLW0642
        refund_tx = refund_tx._vexpay_w()
        self.vexpay_reported = "refund_pending"
        try:
            confirmed = vexpay_odoo.reverse(
                self.provider_id._vexpay_client(self.vexpay_livemode), self.vexpay_payment_id, self.vexpay_method)
        except core.ApiError as err:
            self.vexpay_reported = "paid"
            _logger.warning("VEX Pay reversal of %s refused: %s", self.reference, err.error_class)
            raise UserError(_(
                "VEX Pay couldn't reverse this payment (%s). Make the refund to your customer by hand "
                "and record it in Odoo.", err.code or err.error_class)) from None
        refund_tx.write({"vexpay_payment_id": self.vexpay_payment_id, "vexpay_method": self.vexpay_method,
                         "vexpay_livemode": self.vexpay_livemode})
        if confirmed:
            self.write({"vexpay_reported": "refunded", "vexpay_status": "REVERSED"})
            refund_tx._set_done()
        else:
            refund_tx._set_pending(state_message=_("VEX Pay is processing the refund."))
        if hasattr(refund_tx, "_try_post_process"):
            # Odoo 20 post-processes a state set outside its processing cron right away.
            refund_tx._try_post_process()
        return confirmed
