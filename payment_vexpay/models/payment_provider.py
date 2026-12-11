import logging
import uuid

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.release import version as odoo_version

from .. import vexpay_odoo
from ..vexpay_odoo import core

_logger = logging.getLogger(__name__)

ADMIN = "base.group_system"


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(selection_add=[("vexpay", "VEX Pay")], ondelete={"vexpay": "set default"})

    # One provider record per company (Odoo copies it for each company on install), so each
    # company has its own keys, its own VEX Pay account and its own webhook endpoint.
    vexpay_test_api_key = fields.Char(
        string="VEX Pay test key", copy=False, groups=ADMIN,
        help="Used while the provider is in Test mode.",
    )
    vexpay_live_api_key = fields.Char(
        string="VEX Pay live key", copy=False, groups=ADMIN,
        help="Used once the provider is Enabled.",
    )
    vexpay_test_webhook_id = fields.Char(copy=False, groups=ADMIN, readonly=True)
    vexpay_test_webhook_secret = fields.Char(copy=False, groups=ADMIN, readonly=True)
    vexpay_live_webhook_id = fields.Char(copy=False, groups=ADMIN, readonly=True)
    vexpay_live_webhook_secret = fields.Char(copy=False, groups=ADMIN, readonly=True)
    vexpay_webhook_status = fields.Char(string="VEX Pay notifications", copy=False, readonly=True)

    # === COMPUTE METHODS === #

    def _compute_feature_support_fields(self):
        super()._compute_feature_support_fields()
        self.filtered(lambda p: p.code == "vexpay").update({"support_refund": "full_only"})

    def _get_supported_currencies(self):
        supported = super()._get_supported_currencies()
        if self.code == "vexpay":
            supported = supported.filtered(lambda c: c.name in vexpay_odoo.SUPPORTED_CURRENCIES)
        return supported

    def _get_default_payment_method_codes(self):
        self.ensure_one()
        if self.code != "vexpay":
            return super()._get_default_payment_method_codes()
        return {"vexpay"}

    # === CRUD === #

    @api.model_create_multi
    def create(self, vals_list):
        providers = super().create(vals_list)
        providers.filtered(lambda p: p.code == "vexpay")._vexpay_after_save(set().union(*(v.keys() for v in vals_list)))
        return providers

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get("vexpay_internal_write"):
            self.filtered(lambda p: p.code == "vexpay")._vexpay_after_save(set(vals))
        return res

    def _vexpay_after_save(self, changed):
        """Checks a new key with VEX Pay, then registers the webhook when the provider is on."""
        # Odoo 18 and 19 turn a provider on with `state`; Odoo 20 with `active`, `is_published`
        # and `is_live`.
        relevant = {"vexpay_test_api_key", "vexpay_live_api_key", "state", "company_id", "active",
                    "is_published", "is_live"}
        if not changed & relevant:
            return
        for provider in self.sudo():
            for live, field in ((False, "vexpay_test_api_key"), (True, "vexpay_live_api_key")):
                if field in changed and provider[field]:
                    provider._vexpay_check_key(live)
            if provider._vexpay_is_on():
                if not provider._vexpay_api_key():
                    raise ValidationError(
                        _("Add your VEX Pay live key before turning the provider on.")
                        if provider._vexpay_is_live()
                        else _("Add your VEX Pay test key before turning the provider on."))
                provider._vexpay_ensure_webhook()

    # === VEX PAY === #

    def _vexpay_is_live(self):
        """Live key or test key. Odoo 18/19: state "enabled"; Odoo 20: is_live."""
        if "is_live" in self._fields:
            return bool(self.is_live)
        return self.state == "enabled"

    def _vexpay_is_on(self):
        """Offered to customers. Odoo 18/19: state test or enabled; Odoo 20: active and published."""
        if "state" in self._fields:
            return self.state != "disabled"
        return bool(self.active and self.is_published)

    def _vexpay_api_key(self, live=None):
        self.ensure_one()
        live = self._vexpay_is_live() if live is None else live
        return self.sudo()["vexpay_live_api_key" if live else "vexpay_test_api_key"] or ""

    def _vexpay_webhook_secret(self, live):
        self.ensure_one()
        return self.sudo()["vexpay_live_webhook_secret" if live else "vexpay_test_webhook_secret"] or None

    def _vexpay_client(self, live=None):
        """The shared core's client for this provider, identified as vexpay-odoo + the Odoo version."""
        self.ensure_one()
        key = self._vexpay_api_key(live)
        if not key:
            raise UserError(_("VEX Pay has no key for this mode. Add it in the provider's settings."))
        base_url = vexpay_odoo.get_param(self.env, "payment_vexpay.api_url", core.DEFAULT_BASE_URL)
        return vexpay_odoo.make_client(key, odoo_version, base_url, transport=self._vexpay_transport())

    def _vexpay_transport(self):
        """Hook for tests: None uses the core's ``requests`` transport."""
        return None

    def _vexpay_check_key(self, live):
        try:
            valid = vexpay_odoo.validate_key(self._vexpay_client(live))
        except core.ApiError as err:
            _logger.warning("VEX Pay key check failed for provider %s: %s", self.id, err.error_class)
            raise ValidationError(_("VEX Pay could not be reached to check the key. Try again in a few minutes.")) from None
        if not valid:
            raise ValidationError(_("The VEX Pay key is not valid."))

    def _vexpay_ensure_webhook(self):
        """Registers (or updates) this provider's VEX Pay webhook endpoint for the current mode.

        A local base URL (localhost, a private address) can't receive webhooks: registration is
        skipped and the provider shows why; the 10-minute re-check still settles payments.
        """
        self.ensure_one()
        live = self._vexpay_is_live()
        mode = "live" if live else "test"
        base_url = self.get_base_url()
        if not vexpay_odoo.is_public_url(base_url):
            self.with_context(vexpay_internal_write=True).write({
                "vexpay_webhook_status": _(
                    "Not registered: %s is not reachable from the internet. Payments are still "
                    "checked every 10 minutes.", base_url),
            })
            return False
        url = vexpay_odoo.webhook_url(base_url)
        params = {"url": url, "events": vexpay_odoo.WEBHOOK_EVENTS}
        client = self._vexpay_client(live)
        endpoint_id = self.sudo()[f"vexpay_{mode}_webhook_id"]
        try:
            if endpoint_id and self._vexpay_webhook_secret(live):
                try:
                    client.update_webhook_endpoint(endpoint_id, params)
                    self.with_context(vexpay_internal_write=True).write({
                        "vexpay_webhook_status": _("Registered: %s", url)})
                    return True
                except core.ApiError as err:
                    if err.error_class != "not_found":
                        raise
            created = client.create_webhook_endpoint(params, f"vexpay-odoo-webhook-{uuid.uuid4()}")
        except core.ApiError as err:
            _logger.warning("VEX Pay webhook registration failed for provider %s: %s", self.id, err.error_class)
            raise ValidationError(_("VEX Pay could not register the notifications URL. Try again in a few minutes.")) from None
        self.with_context(vexpay_internal_write=True).sudo().write({
            f"vexpay_{mode}_webhook_id": created.get("id") or False,
            f"vexpay_{mode}_webhook_secret": created.get("secret") or False,
            "vexpay_webhook_status": _("Registered: %s", url),
        })
        return True
