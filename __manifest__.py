{
    "name": "Somaza - Cobranças WhatsApp",
    "version": "18.0.1.0.0",
    "summary": "Fila de revisão de cobranças com trava de acordo e envio WhatsApp via n8n",
    "license": "LGPL-3",
    "author": "Somaza",
    "depends": ["base", "account", "mail"],
    "data": [
        "security/ir.model.access.csv",
        "security/ir_rule.xml",
        "views/cobranca_views.xml",
    ],
    "application": True,
    "installable": True,
}
