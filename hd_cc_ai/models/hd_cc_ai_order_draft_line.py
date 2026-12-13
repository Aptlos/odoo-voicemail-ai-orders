from odoo import api, fields, models

from ..tools import order_matching


class HdCcAiOrderDraftLine(models.Model):
    _name = 'hd.cc.ai.order.draft.line'
    _description = 'AI Order Draft Line'

    draft_id = fields.Many2one('hd.cc.ai.order.draft', ondelete='cascade', required=True, index=True)
    sequence = fields.Integer(default=10)

    mention_text = fields.Char(readonly=True, help='Raw phrase, e.g. "2 буханки сірого".')
    product_text = fields.Char(
        readonly=True,
        help='Product name without quantity, e.g. "сірий хліб" — this is what gets '
             'fuzzy-matched against catalog candidates, not the noisier mention_text.')
    qty_heard = fields.Float(readonly=True)
    unit_heard = fields.Char(readonly=True)

    product_id = fields.Many2one('product.template', string='Product')
    candidate_summary = fields.Char(
        readonly=True, help='Top candidates considered and their fuzzy-match scores.')
    product_match_score = fields.Float(readonly=True, help='Raw fuzzy-match score, 0-100.')
    product_match_confidence = fields.Float(
        readonly=True, help='Combined confidence of all evidence sources -- see evidence_summary.')
    llm_choice_product_id = fields.Many2one(
        'product.template', string='LLM choice', readonly=True,
        help='The product the LLM picked from this delivery point\'s own assortment.')
    llm_choice_certainty = fields.Selection(
        [('high', 'Sure'), ('low', 'Unsure')], string='LLM certainty', readonly=True,
        help='An unsure choice only ever counts against other candidates, never for its own.')
    llm_choice_reason = fields.Char(string='LLM reason', readonly=True)
    evidence_summary = fields.Text(
        string='Evidence', readonly=True,
        help='Every source\'s vote (fuzzy + history, LLM, learned aliases per level) '
             'and how they combined into product_match_confidence.')

    qty_history_reference = fields.Float(
        readonly=True, help='Quantity of this product in the client\'s last confirmed order, if any.')
    qty_anomaly_score = fields.Float(readonly=True)

    unit_mismatch = fields.Boolean(
        readonly=True,
        help='The unit heard (e.g. "ящик") is not the piece unit the order line counts in, '
             'so qty_heard cannot be used as-is -- convert qty_final by hand.')

    qty_final = fields.Float(
        string='Quantity', help='Used as-is for the created order line — never silently '
                                 'rewritten from history, only flagged via qty_anomaly_score.')

    qty_in_existing_order = fields.Float(
        string='Already ordered', compute='_compute_qty_in_existing_order',
        help='First-trade quantity of this product in the order that already exists for this '
             'delivery point and date, if any -- what "Add" would add to and "Replace" would overwrite.')

    asr_confidence = fields.Float(
        string='Recognition confidence', readonly=True,
        help='Lowest AWS Transcribe confidence among the words of this mention. '
             '0 = unknown (no word confidences, or the mention was paraphrased).')

    line_confidence = fields.Float(compute='_compute_line_confidence', store=True)
    needs_review = fields.Boolean(compute='_compute_needs_review', store=True)

    @api.depends('product_id', 'draft_id.existing_order_id')
    def _compute_qty_in_existing_order(self):
        for rec in self:
            order_lines = rec.draft_id.existing_order_id.sale_order_wizard_lines.filtered(
                lambda l: l.product_template_id == rec.product_id) if rec.product_id else []
            rec.qty_in_existing_order = sum(l.product_uom_qty for l in order_lines)

    @api.depends('product_match_confidence', 'qty_anomaly_score', 'unit_mismatch', 'asr_confidence')
    def _compute_line_confidence(self):
        threshold = float(self.env['asterisk_plus.settings'].sudo().get_param('ai_asr_min_word_confidence') or 0.6)
        for rec in self:
            rec.line_confidence = order_matching.line_confidence(
                rec.product_match_confidence, rec.qty_anomaly_score, rec.unit_mismatch,
                asr_confidence=rec.asr_confidence or None, asr_threshold=threshold)

    @api.depends('line_confidence')
    def _compute_needs_review(self):
        threshold = self.env['asterisk_plus.settings'].sudo().get_param('ai_min_confidence') or 0.8
        for rec in self:
            rec.needs_review = rec.line_confidence < float(threshold)
