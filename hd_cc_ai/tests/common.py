from datetime import date, timedelta

from odoo import Command
from odoo.tests.common import TransactionCase


class HdCcAiCommon(TransactionCase):
    """Shared fixtures for hd_cc_ai tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company

        if not cls.env.user.tz:
            cls.env.user.tz = 'Europe/Kyiv'

        cls.env['asterisk_plus.settings'].set_param('transcript_calls', False)

        cls.counterparty = cls.env['res.partner'].create({
            'name': 'AI Test Counterparty',
            'type': 'counterparty',
        })
        cls.delivery_point = cls.env['res.partner'].create({
            'name': 'AI Test Delivery Point',
            'type': 'delivery_point',
            'parent_id': cls.counterparty.id,
            'hd_dp_relevance': True,
            'active': True,
        })
        cls.env['hd.cc.partner.phone'].create({
            'partner_id': cls.counterparty.id,
            'value': '+380631112233',
            'partner_type': 'counterparty',
        })

    def make_contract(self, pricelist=None):
        """Wire up a real account.contract the way _get_contract() actually
        requires -- hd_cc_company_for_contract_ids + hd_contract_bread_id
        with a matching hd_accounting_type. No shortcuts: an order can't
        exist without this, so neither can a properly-matched draft.
        """
        if not pricelist:
            pricelist = self.env['product.pricelist'].create({
                'name': 'AI Test Pricelist', 'currency_id': self.company.currency_id.id,
            })
        if self.company.id not in self.counterparty.hd_cc_company_for_contract_ids.ids:
            self.counterparty.write({'hd_cc_company_for_contract_ids': [Command.link(self.company.id)]})
        contract = self.env['account.contract'].create({
            'operation_type': 'sale',
            'partner_id': self.counterparty.id,
            'company_id': self.company.id,
            'hd_accounting_type': 'regulated',
            'hd_pricelist_id': pricelist.id,
            'date_start': date.today() - timedelta(days=365),
        })
        self.delivery_point.write({'hd_contract_bread_id': contract.id})
        return contract

    def make_gln_candidate(self, product_name):
        """Add one orderable product to this delivery point's GLN candidate
        list -- what hd.cc.gln.product.get_lines_for_order() narrows down to.
        """
        tmpl = self.env['product.template'].create({'name': product_name})
        uom_unit = self.env.ref('uom.product_uom_unit')
        unit = self.env['hd.product.unit'].create({
            'name': 'шт.', 'uom_id': uom_unit.id, 'coefficient': 1, 'product_id': tmpl.id,
        })
        gln_product = self.env['hd.cc.gln.product'].search([
            ('counterparty_id', '=', self.counterparty.id),
            ('delivery_point_id', '=', self.delivery_point.id),
            ('company_id', '=', self.company.id),
        ], limit=1)
        if not gln_product:
            gln_product = self.env['hd.cc.gln.product'].create({
                'counterparty_id': self.counterparty.id,
                'delivery_point_id': self.delivery_point.id,
                'company_id': self.company.id,
            })
        self.env['hd.cc.gln.product.line'].create({
            'gln_product_id': gln_product.id,
            'product_id': tmpl.id,
            'product_unit_id': unit.id,
            'product_places_unit_id': unit.id,
            'in_use': True,
            'active': True,
            'period_1c': '2020-01-01 00:00:00',
        })
        return tmpl

    def make_confirmed_order(self, commitment_date, lines_vals=None, order_state='confirmed'):
        """Create a minimal confirmed hd.cc.order.wizard, bypassing the 1C
        constraint/sync paths via `from_1c=True` (the same context flag the
        codebase itself uses for programmatic creation).
        """
        order = self.env['hd.cc.order.wizard'].with_context(
            from_1c=True, dont_chatter=True,
        ).create({
            'partner_id': self.counterparty.id,
            'partner_shipping_id': self.delivery_point.id,
            'company_id': self.company.id,
            'commitment_date': commitment_date,
            'accounting_type': 'regulated',
            'order_state': order_state,
            'sale_order_wizard_lines': lines_vals or [],
        })
        return order

    def make_operator(self, login='ai_test_operator', tz='Europe/Kyiv'):
        """A plain call-center operator: hd_cc user rights only, never
        superuser -- the role that actually confirms drafts under review.
        """
        return self.env['res.users'].create({
            'name': 'AI Test Operator',
            'login': login,
            'email': '%s@example.com' % login,  # chatter on hd_cc orders needs an author address
            'tz': tz,
            'company_id': self.company.id,
            'company_ids': [Command.set(self.company.ids)],
            'groups_id': [Command.set([
                self.env.ref('base.group_user').id,
                self.env.ref('hd_cc.group_hd_cc_user').id,
            ])],
        })
