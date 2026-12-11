# VEX Pay payment provider for Odoo 20.0

`payment_vexpay` adds VEX Pay as a payment provider: customers pay invoices, sales orders and
shop orders on VEX Pay's hosted checkout, and Odoo records the payment.

Works on Odoo.sh and self-hosted Odoo 20.0 (Community and Enterprise). Odoo Online can't install
third-party modules: use VEX Pay payment links there.

> Beta. Try it with a VEX Pay test API key before taking live payments.

## Install

Odoo.sh: add this repository as a submodule on branch `20.0`. Self-hosted:

```bash
git clone -b 20.0 --depth 1 https://github.com/chuventures/vexpay-odoo.git
# add the cloned folder to your addons_path, restart Odoo, then Apps > Update Apps List
```

Then install **Payment Provider: VEX Pay** from Apps and open Invoicing > Configuration >
Payment Providers > VEX Pay to paste your API key.

Guide: https://docs.vexpay.app/odoo · Why VEX Pay for Odoo: https://vexpay.app/odoo-venezuela

One branch per Odoo series: `18.0`, `19.0`, `20.0`. This repository is a read-only mirror;
releases are published from VEX Pay's main repository. Questions and bug reports: open an issue,
or write to hi@vexpay.app.

License: LGPL-3.
