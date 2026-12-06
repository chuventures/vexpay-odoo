from odoo import Command
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from .common import VexPayCommon


@tagged("post_install", "-at_install")
class TestVexPayAccounting(VexPayCommon, AccountTestInvoicingCommon):
    """Task 3.2's spec scenarios with Odoo's accounting: the invoice is paid and the order confirmed
    by Odoo's own post-processing once VEX Pay reports the payment."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.vexpay.journal_id = cls.company_data["default_journal_bank"]
        line = cls.vexpay.journal_id.inbound_payment_method_line_ids.filtered(
            lambda l: l.payment_provider_id == cls.vexpay)
        line.payment_account_id = cls.inbound_payment_method_line.payment_account_id

    def setUp(self):
        self.enable_post_process_patcher = False  # run account_payment's real post-processing
        super().setUp()

    def test_customer_pays_an_invoice(self):
        invoice = self.init_invoice("out_invoice", partner=self.partner, amounts=[100.0],
                                    currency=self.currency_usd, post=True)
        tx = self._vexpay_tx(amount=invoice.amount_total, invoice_ids=[Command.set(invoice.ids)])
        self._pay(tx)
        self.assertEqual(tx.state, "done")
        self._post_process(tx)
        self.assertTrue(tx.payment_id, "an Odoo payment is created in the provider's journal")
        self.assertEqual(tx.payment_id.journal_id, self.vexpay.journal_id)
        self.assertIn(invoice.payment_state, ("paid", "in_payment"))

    def test_underpaid_invoice_stays_unpaid(self):
        invoice = self.init_invoice("out_invoice", partner=self.partner, amounts=[100.0],
                                    currency=self.currency_usd, post=True)
        tx = self._vexpay_tx(amount=invoice.amount_total, invoice_ids=[Command.set(invoice.ids)])
        self._pay(tx, method="USDT", underpaid=True, amount="60.00", currency="USDT")
        self._post_process(tx)
        self.assertEqual(tx.state, "error")
        self.assertFalse(tx.payment_id)
        self.assertEqual(invoice.payment_state, "not_paid")

    def test_late_pending_creates_no_second_payment(self):
        invoice = self.init_invoice("out_invoice", partner=self.partner, amounts=[100.0],
                                    currency=self.currency_usd, post=True)
        tx = self._vexpay_tx(amount=invoice.amount_total, invoice_ids=[Command.set(invoice.ids)])
        payment, _res = self._pay(tx)
        self._post_process(tx)
        first = tx.payment_id
        self._webhook(tx, "payment.pending", dict(payment, status="PENDING"))
        self._post_process(tx)
        self.assertEqual(tx.state, "done")
        self.assertEqual(tx.payment_id, first)
        self.assertEqual(self.env["account.payment"].search_count([("payment_transaction_id", "=", tx.id)]), 1)

    def test_shop_order_is_confirmed(self):
        if "sale.order" not in self.env:
            self.skipTest("sale is not installed")
        order = self.env["sale.order"].sudo().create({
            "partner_id": self.partner.id,
            "order_line": [Command.create({"product_id": self.product_a.id, "product_uom_qty": 1, "price_unit": 100.0})],
        })
        tx = self._vexpay_tx(amount=order.amount_total, currency_id=order.currency_id.id,
                             sale_order_ids=[Command.set(order.ids)])
        self._pay(tx)
        self._post_process(tx)
        self.assertEqual(order.state, "sale")
