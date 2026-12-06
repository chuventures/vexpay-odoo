"""Odoo 18's payment framework hooks for VEX Pay. The logic is in vexpay_transaction.py.

Odoo 18 names: ``_handle_notification_data`` -> ``_get_tx_from_notification_data`` ->
``_process_notification_data``; the refund is ``_send_refund_request(amount_to_refund)`` on the
source transaction, which creates the refund transaction.
"""

from odoo import _, models
from odoo.exceptions import ValidationError


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    _sql_constraints = [
        ("vexpay_reference_unique", "UNIQUE(vexpay_reference)", "A VEX Pay reference belongs to one transaction only."),
    ]

    def _get_specific_rendering_values(self, processing_values):
        res = super()._get_specific_rendering_values(processing_values)
        if self.provider_code != "vexpay":
            return res
        return self._vexpay_create_session()

    def _vexpay_process_update(self, update):
        """Runs one VEX Pay update through Odoo's notification flow; True when something moved."""
        self.ensure_one()
        before = (self.state, self.vexpay_status, self.vexpay_reported)
        self.env["payment.transaction"]._handle_notification_data(
            "vexpay", dict(update, reference=self.vexpay_reference))
        return (self.state, self.vexpay_status, self.vexpay_reported) != before

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        tx = super()._get_tx_from_notification_data(provider_code, notification_data)
        if provider_code != "vexpay" or len(tx) == 1:
            return tx
        tx = self.search([
            ("vexpay_reference", "=", notification_data.get("reference")),
            ("provider_code", "=", "vexpay"),
        ], limit=1)
        if not tx:
            raise ValidationError(_("VEX Pay: no transaction found for this reference."))
        return tx

    def _process_notification_data(self, notification_data):
        super()._process_notification_data(notification_data)
        if self.provider_code != "vexpay":
            return
        self._vexpay_apply(notification_data)

    def _send_refund_request(self, amount_to_refund=None):
        if self.provider_code != "vexpay":
            return super()._send_refund_request(amount_to_refund=amount_to_refund)
        # Checked before the refund transaction exists: a refund VEX Pay can't make creates nothing.
        self._vexpay_check_refundable(amount_to_refund)
        refund_tx = super()._send_refund_request(amount_to_refund=amount_to_refund)
        self._vexpay_reverse(refund_tx)
        return refund_tx
