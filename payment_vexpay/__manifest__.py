{
    "name": "Payment Provider: VEX Pay",
    "version": "18.0.1.0.1",
    "category": "Accounting/Payment Providers",
    "sequence": 350,
    "summary": "Customers pay invoices, sales orders and shop orders on VEX Pay's hosted checkout.",
    "description": " ",  # Non-empty: the Apps page uses static/description/index.html.
    "author": "Chu Ventures",
    "website": "https://vexpay.app",
    "depends": ["payment"],
    "data": [
        "views/payment_vexpay_templates.xml",
        "views/payment_provider_views.xml",
        "data/payment_method_data.xml",
        "data/payment_provider_data.xml",
        "data/ir_cron_data.xml",
    ],
    "images": ["static/description/banner.png"],
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "license": "LGPL-3",
    "installable": True,
}
