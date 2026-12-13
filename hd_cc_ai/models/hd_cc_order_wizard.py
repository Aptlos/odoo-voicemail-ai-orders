from odoo import api, models


class HdCcOrderWizard(models.Model):
    _inherit = 'hd.cc.order.wizard'

    @api.model
    def get_recent_confirmed_order(self, partner_id, partner_shipping_id, company_id,
                                    before_date=None, limit=1):
        """Most recent confirmed order for this delivery point, regardless of
        exact date — unlike `calculate_lw_qty`, which only looks at exactly
        `commitment_date - 1 week`. Used as a recency prior/anomaly baseline
        for AI order-draft matching.
        """
        domain = [
            ('order_state', '=', 'confirmed'),
            ('company_id', '=', company_id),
            ('partner_id', '=', partner_id),
            ('partner_shipping_id', '=', partner_shipping_id),
        ]
        if before_date:
            domain.append(('commitment_date', '<=', before_date))
        return self.search(domain, order='commitment_date desc, id desc', limit=limit)
