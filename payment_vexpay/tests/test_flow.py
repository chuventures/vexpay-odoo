from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.payment_vexpay import vexpay_odoo
from odoo.addons.payment_vexpay.controllers.main import webhook_response

from .common import VexPayCommon
from .fake_vexpay import payment_event, signed

QUIET = 11  # minutes: past the sweep's 10 quiet minutes


@tagged("post_install", "-at_install")
class TestVexPayFlow(VexPayCommon):
    """Tasks 3.1 to 3.3 and 4.1 without accounting (see test_accounting for invoices and orders)."""

    # --- 3.1 redirect flow ---

    def test_rendering_values_create_the_session(self):
        tx = self._create_transaction("redirect", reference="INV/2026/00012-1")
        values = tx._get_processing_values()
        session = self.fake.sessions[tx.provider_reference]
        db_tag = vexpay_odoo.get_param(self.env, "database.uuid").replace("-", "")[:8]
        self.assertEqual(tx.vexpay_reference, f"odoo_{db_tag}_INV.2026.00012-1")
        self.assertEqual(session["reference"], tx.vexpay_reference)
        self.assertEqual(session["amountUsd"], 100.0)
        self.assertNotIn("amountVes", session)
        self.assertTrue(session["successUrl"].endswith("/payment/vexpay/return"))
        self.assertIn(f'action="https://pay.vexpay.app/pay/{tx.provider_reference}"', values["redirect_form_html"])
        self.assertIn('name="lang"', values["redirect_form_html"])
        create = self.fake.calls_to("POST", "/v1/checkout/sessions")[-1]
        self.assertEqual(create["headers"]["Idempotency-Key"], tx.vexpay_reference)

    def test_ves_is_charged_as_the_exact_bolivar_amount(self):
        tx = self._vexpay_tx(currency_id=self.currency_ves.id, amount=4321.5)
        session = self.fake.sessions[tx.provider_reference]
        self.assertEqual(session["amountVes"], 4321.5)
        self.assertNotIn("amountUsd", session)

    def test_reference_too_long_is_an_error_never_truncated(self):
        tx = self._create_transaction("redirect", reference="INV/2026/" + "0" * 60)
        with self.assertRaisesRegex(Exception, "too long"):
            tx._vexpay_create_session()
        self.assertFalse(self.fake.calls_to("POST", "/v1/checkout/sessions"))

    # --- 3.2 webhooks and the transaction mapping (D4) ---

    def test_completed_marks_the_transaction_done(self):
        tx = self._vexpay_tx()
        payment, (status, _body) = self._pay(tx)
        self.assertEqual(status, 200)
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.vexpay_payment_id, payment["paymentId"])
        self.assertEqual(tx.vexpay_method, "C2P")
        self.assertEqual(tx.vexpay_reported, "paid")

    def test_pending_then_completed(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference, status="PENDING", method="PAGO_MOVIL")
        self._webhook(tx, "payment.pending", payment)
        self.assertEqual(tx.state, "pending")
        payment["status"] = "COMPLETED"
        self._webhook(tx, "payment.completed", payment)
        self.assertEqual(tx.state, "done")

    def test_late_pending_after_done_changes_nothing(self):
        tx = self._vexpay_tx()
        payment, _res = self._pay(tx)
        last_change = tx.last_state_change
        status, _body = self._webhook(tx, "payment.pending", dict(payment, status="PENDING"))
        self.assertEqual(status, 200)
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.vexpay_status, "COMPLETED")
        self.assertEqual(tx.last_state_change, last_change)

    def test_duplicate_completed_is_applied_once(self):
        tx = self._vexpay_tx()
        payment, _res = self._pay(tx)
        last_change = tx.last_state_change
        self._webhook(tx, "payment.completed", payment)
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.last_state_change, last_change)

    def test_underpaid_goes_to_error_with_the_amount_received(self):
        tx = self._vexpay_tx()
        self._pay(tx, method="USDT", underpaid=True, amount="95.00", currency="USDT")
        self.assertEqual(tx.state, "error")
        self.assertIn("95.00 USDT", tx.state_message)
        self.assertEqual(tx.vexpay_follow_up, "underpaid")

    def test_failed_while_the_session_is_open_keeps_waiting(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference, status="FAILED")
        self.fake.sessions[tx.provider_reference]["status"] = "failed"
        self._webhook(tx, "payment.failed", payment)
        self.assertEqual(tx.state, "draft")
        self.assertEqual(tx.vexpay_status, "FAILED")

    def test_failed_once_the_session_closed_cancels(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference, status="FAILED")
        self.fake.sessions[tx.provider_reference]["status"] = "expired"
        self._webhook(tx, "payment.failed", payment)
        self.assertEqual(tx.state, "cancel")

    @mute_logger("odoo.addons.payment_vexpay.controllers.main")
    def test_bad_signature_is_refused_with_no_effect(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference)
        status, body = self._webhook(tx, "payment.completed", payment, secret="whsec_someone_else")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "Invalid signature"})
        self.assertEqual(tx.state, "draft")

    def _signed_completed(self, tx):
        payment = self.fake.pay(tx.provider_reference)
        secret = tx.provider_id._vexpay_webhook_secret(tx.vexpay_livemode)
        return signed(payment_event("payment.completed", tx.vexpay_reference, tx.provider_reference, payment), secret)

    @mute_logger("odoo.addons.payment_vexpay.controllers.main")
    def test_webhook_error_leaves_nothing_half_applied(self):
        # Found in Docker (2026-12-07): the route answered 500 but kept what it wrote before the
        # error, so VEX Pay's retry found the status already stored and changed nothing.
        tx = self._vexpay_tx()
        raw, header = self._signed_completed(tx)

        def half_applied(record, update):
            record._vexpay_w().write({"vexpay_status": "COMPLETED", "vexpay_reported": "paid"})
            raise ValueError("Odoo failed half way")

        with patch.object(type(tx), "_vexpay_process_update", half_applied):
            self.assertEqual(webhook_response(self.env, raw, header), (500, {"error": "Not applied"}))
        tx.invalidate_recordset()
        self.assertFalse(tx.vexpay_status)
        self.assertEqual(tx.vexpay_reported, "none")

        # VEX Pay sends it again: now it applies.
        self.assertEqual(webhook_response(self.env, raw, header)[0], 200)
        self._settle()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "done")

    def test_concurrent_update_is_left_to_odoo_to_retry(self):
        # Found in Docker (2026-12-07): a webhook racing the refund got "could not serialize
        # access" and answered 500 instead of letting Odoo retry the request.
        tx = self._vexpay_tx()
        raw, header = self._signed_completed(tx)
        with patch.object(type(tx), "_vexpay_process_update",
                          side_effect=psycopg2.errors.SerializationFailure("concurrent update")):
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                webhook_response(self.env, raw, header)

    def test_another_integrations_payment_is_acknowledged(self):
        tx = self._vexpay_tx()
        payment = self.fake.pay(tx.provider_reference)
        tx._vexpay_w().vexpay_reference = "tn_123"  # as if it were Tiendanube's
        status, body = self._webhook(tx, "payment.completed", payment)
        self.assertEqual((status, body), (200, {"received": True}))
        self.assertEqual(tx.state, "draft")

    def test_messages_never_name_a_bank_or_processor(self):
        tx = self._vexpay_tx()
        self._pay(tx, method="USDT", underpaid=True, amount="1.00", currency="USDT")
        for word in ("R4", "BNC", "Banesco", "Mercantil", "Sofitasa", "Wava", "0xProcessing", "Bancamiga"):
            self.assertNotIn(word.lower(), (tx.state_message or "").lower())

    # --- 3.3 the sweep (D5) ---

    def _age(self, *txs):
        old = fields.Datetime.now() - timedelta(minutes=QUIET)
        self.env.flush_all()  # a pending ORM write would set write_date again
        self.env.cr.execute("UPDATE payment_transaction SET write_date = %s WHERE id IN %s", [old, tuple(t.id for t in txs)])
        self.env["payment.transaction"].invalidate_model(["write_date"])

    def test_webhook_lost_is_settled_by_the_sweep(self):
        tx = self._vexpay_tx()
        self.fake.pay(tx.provider_reference)  # paid, but no webhook arrives
        self.assertEqual(self.env["payment.transaction"]._cron_vexpay_sync(), 0, "not quiet for 10 minutes yet")
        self._age(tx)
        self.assertEqual(self.env["payment.transaction"]._cron_vexpay_sync(), 1)
        self._settle()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "done")

    @mute_logger("odoo.addons.payment_vexpay.models.vexpay_transaction")
    def test_one_failing_record_does_not_stop_the_batch(self):
        broken = self._vexpay_tx(reference="BROKEN-1")
        good = self._vexpay_tx(reference="GOOD-1")
        self.fake.pay(good.provider_reference)
        self.fake.fail[("GET", f"/v1/checkout/sessions/{broken.provider_reference}")] = (500, {"error": "boom"})
        self._age(broken, good)
        self.env["payment.transaction"]._cron_vexpay_sync()
        self._settle()
        (broken | good).invalidate_recordset()
        self.assertEqual(good.state, "done")
        self.assertEqual(broken.state, "draft")
        self.assertEqual(broken.vexpay_last_error, "api")
        self.assertTrue(broken.vexpay_last_check)

    def test_expired_session_cancels(self):
        tx = self._vexpay_tx()
        self.fake.sessions[tx.provider_reference]["status"] = "expired"
        self._age(tx)
        self.env["payment.transaction"]._cron_vexpay_sync()
        self._settle()
        tx.invalidate_recordset()
        self.assertEqual(tx.state, "cancel")

    # --- 4.1 refunds (D6) ---

    def _refund(self, tx):
        tx.action_refund()
        return tx.child_transaction_ids.filtered(lambda t: t.operation == "refund")

    def test_full_refund_reverses_in_vex_pay(self):
        self.assertEqual(self.vexpay.support_refund, "full_only")
        tx = self._vexpay_tx()
        payment, _res = self._pay(tx)
        refund = self._refund(tx)
        self.assertEqual(len(refund), 1)
        self.assertEqual(refund.state, "done")
        self.assertEqual(refund.amount, -tx.amount)
        self.assertTrue(self.fake.calls_to("POST", f"/v1/payments/{payment['paymentId']}/reverse"))
        self.assertEqual(tx.vexpay_reported, "refunded")

    def test_payment_vex_pay_cannot_reverse_is_refunded_by_hand(self):
        tx = self._vexpay_tx()
        self._pay(tx, method="PAGO_MOVIL")
        with self.assertRaisesRegex(UserError, "by hand"):
            with self.env.cr.savepoint():
                tx.action_refund()
        self.assertFalse(tx.child_transaction_ids)
        self.assertFalse(self.fake.calls_to("POST", r"/v1/payments/.*/reverse"))
        self.assertEqual(tx.vexpay_reported, "paid")

    @mute_logger("odoo.addons.payment_vexpay.models.vexpay_transaction")
    def test_reversal_refused_by_vex_pay_creates_nothing(self):
        tx = self._vexpay_tx()
        payment, _res = self._pay(tx)
        self.fake.fail[("POST", f"/v1/payments/{payment['paymentId']}/reverse")] = (400, {"error": "reverse_window_closed"})
        with self.assertRaisesRegex(UserError, "by hand"):
            with self.env.cr.savepoint():
                tx.action_refund()
        tx.invalidate_recordset()
        self.assertFalse(tx.child_transaction_ids)
        self.assertEqual(tx.vexpay_reported, "paid")
