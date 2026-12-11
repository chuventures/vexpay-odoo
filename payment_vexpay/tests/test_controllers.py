from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.payment.tests.http_common import PaymentHttpCommon

from .common import VexPayCommon
from .fake_vexpay import payment_event, signed


@tagged("post_install", "-at_install")
class TestVexPayControllers(VexPayCommon, PaymentHttpCommon):
    """Task 3.1 and 3.2 over HTTP: Odoo's /payment/transaction route, the return and the webhook."""

    def test_pay_route_sends_the_customer_to_the_hosted_checkout(self):
        self.vexpay.is_published = True  # offered to portal and public customers
        values = self._prepare_transaction_values(self.payment_method_id, None, "redirect")
        values["tokenization_requested"] = False
        try:
            processing = self._get_processing_values(**values)
        except Exception as err:
            self.fail(f"/payment/transaction refused: {err!r} {getattr(err, '__dict__', '')}")
        tx = self.env["payment.transaction"].sudo().search([("reference", "=", processing["reference"])])
        self.assertEqual(tx.provider_code, "vexpay")
        self.assertTrue(tx.vexpay_reference.startswith("odoo_"))
        self.assertIn(f"https://pay.vexpay.app/pay/{tx.provider_reference}", processing["redirect_form_html"])

    def test_return_shows_the_status_page_and_confirms_nothing(self):
        tx = self._vexpay_tx()
        self.fake.pay(tx.provider_reference)
        response = self._make_http_get_request(self._build_url("/payment/vexpay/return"))
        self.assertTrue(response.url.endswith("/payment/status"))
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "draft")

    def _post_webhook(self, raw, header):
        return self.url_open(self._build_url("/payment/vexpay/webhook"), data=raw,  # data makes it a POST (Odoo 18 has no method argument)
                             headers={"Content-Type": "application/json", "VexPay-Signature": header})

    def test_signed_webhook_over_http(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference)
        secret = self.vexpay._vexpay_webhook_secret(False)
        raw, header = signed(payment_event("payment.completed", tx.vexpay_reference, tx.provider_reference, payment), secret)
        response = self._post_webhook(raw, header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"received": True})
        self._settle()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "done")

    @mute_logger("odoo.addons.payment_vexpay.controllers.main")
    def test_forged_webhook_over_http(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference)
        raw, header = signed(payment_event("payment.completed", tx.vexpay_reference, tx.provider_reference, payment), "whsec_forged")
        response = self._post_webhook(raw, header)
        self.assertEqual(response.status_code, 401)
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "draft")
