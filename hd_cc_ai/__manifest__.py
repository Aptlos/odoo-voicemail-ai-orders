{
    'name': 'HD CC AI',
    'version': '17.0.1.1.0',
    'author': 'Dikovskyi Artem',
    'summary': 'AI-assisted order extraction from call-center voicemails',
    'license': 'LGPL-3',
    'depends': ['base', 'hd_cc', 'hd_cc_asterisk', 'asterisk_plus'],
    'external_dependencies': {
        'python': ['anthropic', 'boto3', 'rapidfuzz'],
    },
    'data': [
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/asterisk_plus_settings_views.xml',
        'views/hd_cc_ai_order_draft_views.xml',
        'views/hd_cc_ai_product_alias_views.xml',
    ],
}
