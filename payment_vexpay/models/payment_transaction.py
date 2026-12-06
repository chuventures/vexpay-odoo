"""Odoo 19's payment framework hooks for VEX Pay. The logic is in vexpay_transaction.py.

Odoo 19 names: ``_process`` -> ``_search_by_reference`` -> ``_validate_amount``
(``_extract_amount_data``) -> ``_apply_updates``; the refund is ``_refund``, which creates the
refund transaction and calls its ``_send_refund_request()``.
"""

from odoo import api, models


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    _vexpay_reference_unique = models.Constraint(
        "UNIQUE(vexpay_reference)", "A VEX Pay reference belongs to one transaction only.",
    )

    def _get_specific_rendering_values(self, processing_values):
        if self.provider_code != "vexpay":
            return super()._get_specific_rendering_values(processing_values)
        return self._vexpay_create_session()

    def _vexpay_process_update(self, update):
        """Runs one VEX Pay update through Odoo's processing flow; True when something moved."""
        self.ensure_one()
        before = (self.state, self.vexpay_status, self.vexpay_reported)
        self._process("vexpay", dict(update, reference=self.vexpay_reference))
        return (self.state, self.vexpay_status, self.vexpay_reported) != before

    @api.model
    def _search_by_reference(self, provider_code, payment_data):
        if provider_code != "vexpay":
            return super()._search_by_reference(provider_code, payment_data)
        return self.search([
            ("vexpay_reference", "=", payment_data.get("reference")),
            ("provider_code", "=", "vexpay"),
        ], limit=1)

    def _extract_amount_data(self, payment_data):
        if self.provider_code != "vexpay":
            return super()._extract_amount_data(payment_data)
        # The checkout session was created by this transaction for its exact amount and currency
        # (a VES amount is charged as exactly that many bolívares); an underpaid payment arrives as
        # its own observation, so Odoo's amount check is skipped.
        return None

    def _apply_updates(self, payment_data):
        if self.provider_code != "vexpay":
            return super()._apply_updates(payment_data)
        self._vexpay_apply(payment_data)

    def _refund(self, amount_to_refund=None):
        if self.provider_code == "vexpay":
            # Checked before the refund transaction exists: a refund VEX Pay can't make creates nothing.
            self._vexpay_check_refundable(amount_to_refund)
        return super()._refund(amount_to_refund=amount_to_refund)

    def _send_refund_request(self):
        if self.provider_code != "vexpay":
            return super()._send_refund_request()
        self.source_transaction_id._vexpay_reverse(self)
