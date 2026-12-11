import json

from odoo import release
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from odoo.addons.payment_vexpay import vexpay_odoo

from .common import PUBLIC_URL, VexPayCommon


@tagged("post_install", "-at_install")
class TestVexPayProvider(VexPayCommon):
    """Tasks 1.1, 2.1 and 2.2: identification, keys, companies, currencies, webhook registration."""

    def test_client_header_names_the_module_and_odoo(self):
        self._vexpay_tx()
        call = self.fake.calls_to("POST", "/v1/checkout/sessions")[-1]
        header = json.loads(call["headers"]["VexPay-Client"])
        self.assertEqual(header["sdk"], "vexpay-odoo")
        self.assertEqual(header["runtime"], "python")
        self.assertEqual(header["app"]["name"], "odoo")
        self.assertEqual(header["app"]["version"], vexpay_odoo.odoo_app_info(release.version)["version"])
        self.assertIn(release.serie.split("~")[-1].split(".")[0], header["app"]["version"])
        self.assertIn("vexpay-odoo/", call["headers"]["User-Agent"])

    def test_invalid_key_is_refused(self):
        with self.assertRaisesRegex(ValidationError, "The VEX Pay key is not valid."):
            with self.env.cr.savepoint():
                self.vexpay.write({"vexpay_test_api_key": "vx_test_wrong"})
        self.assertEqual(self.vexpay.vexpay_test_api_key, "vx_test_good")

    def test_keys_are_admin_only(self):
        for name in ("vexpay_test_api_key", "vexpay_live_api_key", "vexpay_test_webhook_secret",
                     "vexpay_live_webhook_secret"):
            self.assertEqual(self.vexpay._fields[name].groups, "base.group_system", name)

    def test_only_usd_and_ves(self):
        euro = self.env.ref("base.EUR")
        euro.active = True
        supported = self.vexpay._get_supported_currencies()
        self.assertIn(self.currency_usd, supported)
        self.assertIn(self.currency_ves, supported)
        self.assertNotIn(euro, supported)
        self.assertNotIn(self.vexpay, self._available(euro), "Unsupported currency: VEX Pay is not offered for EUR")
        self.assertIn(self.vexpay, self._available(self.currency_usd))

    def test_two_companies(self):
        company_b = self.env["res.company"].create({"name": "Empresa B", "currency_id": self.currency_usd.id})
        provider_b = self.env["payment.provider"].sudo().search(
            [("code", "=", "vexpay"), ("company_id", "=", company_b.id)], limit=1,
        ) or self.vexpay.copy({"company_id": company_b.id})
        provider_b.write({"vexpay_test_api_key": "vx_test_good_b"})
        self._turn_on(provider_b)
        self.assertTrue(provider_b.vexpay_test_webhook_id)
        self.assertNotEqual(provider_b.vexpay_test_webhook_id, self.vexpay.vexpay_test_webhook_id)
        self.assertNotEqual(provider_b.vexpay_test_webhook_secret, self.vexpay.vexpay_test_webhook_secret)
        self.assertEqual(self.fake.webhooks[provider_b.vexpay_test_webhook_id]["key"], "vx_test_good_b")

        tx_b = self._create_transaction("redirect", reference="B-1", provider_id=provider_b.id)
        tx_b._vexpay_create_session()
        self.assertEqual(self.fake.sessions[tx_b.provider_reference]["key"], "vx_test_good_b")
        tx_a = self._vexpay_tx(reference="A-1")
        self.assertEqual(self.fake.sessions[tx_a.provider_reference]["key"], "vx_test_good")

    def test_first_enable_registers_the_webhook(self):
        hook = self.fake.webhooks[self.vexpay.vexpay_test_webhook_id]
        self.assertEqual(hook["url"], PUBLIC_URL + "/payment/vexpay/webhook")
        self.assertIn("payment.completed", hook["events"])
        self.assertTrue(self.vexpay.vexpay_test_webhook_secret)
        self.assertIn("Registered", self.vexpay.vexpay_webhook_status)

    def test_re_enable_updates_instead_of_duplicating(self):
        endpoint, secret = self.vexpay.vexpay_test_webhook_id, self.vexpay.vexpay_test_webhook_secret
        count = len(self.fake.webhooks)
        self._turn_off(self.vexpay)
        self._turn_on(self.vexpay)
        self.assertEqual(len(self.fake.webhooks), count)
        self.assertTrue(self.fake.calls_to("PATCH", f"/v1/webhooks/{endpoint}"))
        self.assertEqual(self.vexpay.vexpay_test_webhook_id, endpoint)
        self.assertEqual(self.vexpay.vexpay_test_webhook_secret, secret)

    def test_endpoint_deleted_in_vex_pay_is_created_again(self):
        old = self.vexpay.vexpay_test_webhook_id
        del self.fake.webhooks[old]
        self._turn_off(self.vexpay)
        self._turn_on(self.vexpay)
        self.assertNotEqual(self.vexpay.vexpay_test_webhook_id, old)
        self.assertIn(self.vexpay.vexpay_test_webhook_id, self.fake.webhooks)

    def test_localhost_skips_registration_with_a_notice(self):
        vexpay_odoo.set_param(self.env, "web.base.url", "http://localhost:8069")
        count = len(self.fake.webhooks)
        self.vexpay.write({"vexpay_test_webhook_id": False, "vexpay_test_webhook_secret": False})
        self._turn_off(self.vexpay)
        self._turn_on(self.vexpay)
        self.assertEqual(len(self.fake.webhooks), count)
        self.assertIn("not reachable from the internet", self.vexpay.vexpay_webhook_status)
        self.assertTrue(self.vexpay._vexpay_is_on())
