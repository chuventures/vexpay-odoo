import copy
from unittest.mock import patch

from odoo.addons.payment.tests.common import PaymentCommon
from odoo.addons.payment_vexpay.controllers.main import process_webhook
from odoo.addons.payment_vexpay import vexpay_odoo
from odoo.addons.payment_vexpay.models.payment_provider import PaymentProvider

from .fake_vexpay import FakeVexPay, payment_event, signed

PUBLIC_URL = "https://erp.tienda-de-prueba.com"


class VexPayCommon(PaymentCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enable_process_patcher = False  # Odoo 20's PaymentCommon skips _process otherwise
        cls.fake = FakeVexPay()
        cls.startClassPatcher(patch.object(PaymentProvider, "_vexpay_transport", lambda self: cls.fake))
        vexpay_odoo.set_param(cls.env, "web.base.url", PUBLIC_URL)
        cls.currency_usd = cls.env.ref("base.USD")
        cls.currency_usd.active = True
        cls.currency_ves = cls.env.ref("base.VES")
        cls.currency_ves.active = True
        Provider = cls.env["payment.provider"].sudo()
        if not Provider.search([("code", "=", "vexpay"), ("company_id", "=", cls.env.company.id)], limit=1):
            # A company created by a test base after install has no copy yet (Odoo 18 doesn't make one).
            Provider.search([("code", "=", "vexpay")], limit=1).copy({"company_id": cls.env.company.id})
        values = {"vexpay_test_api_key": "vx_test_good"}
        if "state" not in Provider._fields:  # Odoo 20: on = active and published, test key
            values.update(is_live=False, is_published=True)
        cls.vexpay = cls._prepare_provider("vexpay", update_values=values)
        cls.provider = cls.vexpay
        cls.payment_method = cls.vexpay.with_context(active_test=False).payment_method_ids.filtered(
            lambda m: m.code == "vexpay")[:1]
        cls.payment_method.active = True
        cls.payment_method_id = cls.payment_method.id
        cls.currency = cls.currency_usd
        cls.amount = 100.0

    def setUp(self):
        super().setUp()
        # The fake lives for the class; each test's changes to it are undone like its database rows.
        saved = copy.deepcopy((self.fake.sessions, self.fake.payments, self.fake.webhooks, self.fake.fail))

        def restore():
            self.fake.sessions, self.fake.payments, self.fake.webhooks, self.fake.fail = saved

        self.addCleanup(restore)
        self.fake.calls = []

    # --- helpers that hide what differs between Odoo 18/19 and 20 ---

    def _settle(self):
        """Odoo 20 queues payment data for its processing cron; run it. Nothing to do on 18/19."""
        if hasattr(self, "_run_processing"):
            self._run_processing()

    @staticmethod
    def _turn_off(provider):
        provider.write({"state": "disabled"} if "state" in provider._fields else {"is_published": False})

    @staticmethod
    def _turn_on(provider):
        provider.write({"state": "test"} if "state" in provider._fields else {"is_published": True})

    @staticmethod
    def _post_process(tx):
        if hasattr(tx, "_post_process_with_lock"):  # Odoo 20
            tx._post_process_with_lock()
        else:
            tx._post_process()

    def _available(self, currency):
        Provider = self.env["payment.provider"].sudo()
        find = getattr(Provider, "_find_available_providers", None) or Provider._get_compatible_providers
        return find(self.company.id, self.partner.id, 100.0, currency_id=currency.id)

    # --- helpers ---

    def _vexpay_tx(self, **values):
        """A redirect transaction whose VEX Pay checkout session exists."""
        tx = self._create_transaction("redirect", **values)
        tx._vexpay_create_session()
        return tx

    def _webhook(self, tx, name, payment, secret=None, now=None):
        """Sends a signed VEX Pay event for the transaction through the webhook controller."""
        secret = secret or tx.provider_id._vexpay_webhook_secret(tx.vexpay_livemode)
        raw, header = signed(payment_event(name, tx.vexpay_reference, tx.provider_reference, payment), secret, now)
        status, body = process_webhook(self.env, raw, header)
        self._settle()
        tx.invalidate_recordset()
        return status, body

    def _pay(self, tx, status="COMPLETED", event="payment.completed", **extra):
        payment = self.fake.pay(tx.provider_reference, status=status, **extra)
        return payment, self._webhook(tx, event, payment)
