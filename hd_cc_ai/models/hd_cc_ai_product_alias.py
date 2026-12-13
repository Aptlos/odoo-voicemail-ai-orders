from odoo import api, fields, models

from ..tools.order_matching import effective_confirmations, phrase_key


class HdCcAiProductAlias(models.Model):
    _name = 'hd.cc.ai.product.alias'
    _description = 'AI Learned Product Phrase Alias'
    _order = 'confirmed_count desc'

    delivery_point_id = fields.Many2one(
        'res.partner', required=True, index=True,
        help='Where the pairing was confirmed. It is strongest evidence for this delivery '
             'point; other delivery points of the same client and other clients of the same '
             'company see it as weaker, borrowed evidence -- the same word can mean a '
             'different product for a different client.')
    counterparty_id = fields.Many2one(
        'res.partner', related='delivery_point_id.parent_id', store=True, index=True)
    company_id = fields.Many2one('res.company', index=True)
    phrase = fields.Char(
        required=True,
        help='Product phrase as first heard, e.g. "сірий хліб". Display only -- '
             'matching goes through phrase_key.')
    phrase_key = fields.Char(
        compute='_compute_phrase_key', store=True, index=True,
        help='Inflection-insensitive form of the phrase ("сірого хліба" and '
             '"сірий хліб" both become "сір хліб") -- see tools.order_matching.phrase_key().')
    product_id = fields.Many2one('product.template', required=True)
    confirmed_count = fields.Integer(
        string='Confirmed by operator', default=0,
        help='How many times an operator finalized this phrase -> product pairing at this '
             'delivery point. Confidence grows with it -- see tools.order_matching.alias_confidence().')
    auto_confirmed_count = fields.Integer(
        string='Auto-confirmed', default=0,
        help='How many times the auto-confirm cron placed an order with this pairing. Counts at '
             'half weight: it is the system agreeing with itself, not ground truth.')
    last_confirmed_date = fields.Datetime(default=fields.Datetime.now)

    _sql_constraints = [
        ('unique_alias', 'UNIQUE(delivery_point_id, phrase_key, product_id)',
         'This phrase/product pairing is already learned for this delivery point.'),
    ]

    @api.depends('phrase')
    def _compute_phrase_key(self):
        for rec in self:
            rec.phrase_key = phrase_key(rec.phrase)

    @api.model
    def register_confirmation(self, delivery_point_id, phrase, product_id, company_id=False, by_operator=True):
        """Record that `phrase` was confirmed to mean `product_id` at this
        delivery point -- called for every line that actually made it into a
        real order (a manual correction is itself a valuable confirmation of
        the *corrected* pairing). by_operator=False for the auto-confirm cron.
        """
        key = phrase_key(phrase)
        if not key or not product_id or not delivery_point_id:
            return self.browse()
        counter = 'confirmed_count' if by_operator else 'auto_confirmed_count'
        existing = self.search([
            ('delivery_point_id', '=', delivery_point_id),
            ('phrase_key', '=', key),
            ('product_id', '=', product_id),
        ], limit=1)
        if existing:
            existing.write({
                counter: existing[counter] + 1,
                'last_confirmed_date': fields.Datetime.now(),
                'company_id': existing.company_id.id or company_id,
            })
            return existing
        return self.create({
            'delivery_point_id': delivery_point_id,
            'phrase': phrase.strip().lower(),
            'product_id': product_id,
            'company_id': company_id,
            counter: 1,
        })

    @api.model
    def counts_by_level(self, delivery_point, company, phrase):
        """How often each product was confirmed for this phrase, per level:
        {'delivery_point': {product_id: n}, 'counterparty': {...}, 'company': {...}},
        n being effective_confirmations() -- auto-confirmations at half weight.
        """
        key = phrase_key(phrase)
        if not key or not delivery_point:
            return {}
        counterparty = delivery_point.parent_id
        domains = {'delivery_point': [('delivery_point_id', '=', delivery_point.id)]}
        if counterparty:
            domains['counterparty'] = [
                ('counterparty_id', '=', counterparty.id), ('delivery_point_id', '!=', delivery_point.id)]
        if company:
            domains['company'] = [('company_id', '=', company.id), ('counterparty_id', '!=', counterparty.id)]

        result = {}
        for level, domain in domains.items():
            groups = self._read_group(
                domain + [('phrase_key', '=', key)], ['product_id'],
                ['confirmed_count:sum', 'auto_confirmed_count:sum'])
            result[level] = {
                product.id: effective_confirmations(by_operator, auto)
                for product, by_operator, auto in groups if by_operator or auto
            }
        return result
