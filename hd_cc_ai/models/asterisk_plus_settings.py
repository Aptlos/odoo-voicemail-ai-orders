from odoo import fields, models


class AsteriskPlusSettings(models.Model):
    _inherit = 'asterisk_plus.settings'

    ai_auto_order_from_voicemail = fields.Boolean(
        string='Create AI Drafts From Voicemail',
        help='Requires "Transcript Calls" (Transcription tab) to also be enabled — '
             'this only routes voicemails into the existing recording/transcription '
             'pipeline, it does not bypass that gate.',
    )
    ai_extractor_impl = fields.Selection(
        [('bedrock', 'Claude in Amazon Bedrock'), ('anthropic', 'Claude (Anthropic API)'),
         ('stub', 'Stub (Testing)')],
        string='Extraction Engine', default='bedrock',
    )
    ai_bedrock_model_id = fields.Char(
        string='Bedrock Model ID', default='anthropic.claude-opus-5-5',
        help='Claude in Amazon Bedrock model ID (Messages-API endpoint), e.g. anthropic.claude-opus-5-5. '
             'Model access must be enabled for it in the Bedrock console of the region below.',
    )
    ai_bedrock_fallback_model_id = fields.Char(
        string='Bedrock Fallback Model ID', default='anthropic.claude-opus-4-8',
        help='Re-runs a request the primary model declines for safety reasons. Empty = no fallback.',
    )
    ai_anthropic_api_key = fields.Char(
        string='Anthropic API Key', groups='base.group_system',
        help='Key from console.anthropic.com. Empty = ANTHROPIC_API_KEY of the Odoo server process.',
    )
    ai_anthropic_model_id = fields.Char(
        string='Anthropic Model ID', default='claude-opus-5-5',
    )
    ai_bedrock_region = fields.Char(
        string='Bedrock Region',
        help='AWS region for Claude in Amazon Bedrock, e.g. eu-central-1. '
             'Empty = the AWS Transcribe region from the Transcription tab.',
    )
    ai_min_confidence = fields.Float(
        string='Auto-Approve Confidence Threshold', default=0.8,
        help='Per-field threshold: every header field and every product line '
             'must reach this confidence for a draft to auto-create an order.',
    )
    ai_fuzzy_high_score = fields.Float(
        string='High-Confidence Fuzzy Match Score (0-100)', default=92.0,
    )
    ai_qty_anomaly_ratio = fields.Float(
        string='Quantity Anomaly Ratio', default=0.75,
        help='Relative deviation from the client\'s recent typical quantity '
             'above which a line is treated as a likely ASR/hearing error.',
    )
    ai_asr_min_word_confidence = fields.Float(
        string='Min. Speech Recognition Confidence', default=0.6,
        help='AWS Transcribe scores every word it hears. Words below this are shown to the LLM as '
             'uncertain ([?]), and a product line containing one is never auto-confirmed.',
    )
    ai_llm_product_choice = fields.Boolean(
        string='LLM Chooses From Assortment', default=True,
        help='After fuzzy matching, ask the LLM which product of the delivery point\'s own '
             'assortment each mention means ("сірий" -> Дарницький). One extra model call '
             'per draft; its answer is one vote among the other evidence, never final on its own.',
    )
    ai_llm_choice_confidence = fields.Float(
        string='LLM Choice Confidence', default=0.6,
        help='Weight of the LLM\'s vote. Keep it below the auto-approve threshold so the '
             'LLM alone never places an order -- it must agree with history or learned aliases.',
    )
    ai_fallback_responsible_user_id = fields.Many2one(
        'res.users', string='AI Drafts Fallback Responsible',
        help='Used to notify/assign a draft for review when the delivery '
             'point\'s department has no resolvable manager.',
    )
    ai_default_company_id = fields.Many2one(
        'res.company', string='AI Drafts Default Company',
        help='Company for a voicemail order when the resolved delivery point has '
             'no company of its own (hd_dp_company_id). Empty = the current company.',
    )
    ai_order_user_id = fields.Many2one(
        'res.users', string='Create Auto Orders As',
        help='User the auto-confirm cron creates orders on behalf of. Must have '
             'call-center rights and a timezone -- hd_cc order line generation '
             'converts the commitment date using the acting user\'s timezone, '
             'which the system user running crons does not have. '
             'Empty = the cron\'s own user.',
    )
