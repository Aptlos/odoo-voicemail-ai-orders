from datetime import date, timedelta

from odoo.tests import tagged

from .common import HdCcAiCommon


@tagged('post_install', '-at_install')
class TestGetRecentConfirmedOrder(HdCcAiCommon):
    def test_finds_order_regardless_of_exact_week_offset(self):
        old_order = self.make_confirmed_order(date.today() - timedelta(days=10))

        found = self.env['hd.cc.order.wizard'].get_recent_confirmed_order(
            self.counterparty.id, self.delivery_point.id, self.company.id,
            before_date=date.today(),
        )
        self.assertEqual(found, old_order)

    def test_picks_most_recent_when_several_exist(self):
        self.make_confirmed_order(date.today() - timedelta(days=20))
        newer_order = self.make_confirmed_order(date.today() - timedelta(days=5))

        found = self.env['hd.cc.order.wizard'].get_recent_confirmed_order(
            self.counterparty.id, self.delivery_point.id, self.company.id,
            before_date=date.today(),
        )
        self.assertEqual(found, newer_order)

    def test_returns_empty_recordset_when_no_order_exists(self):
        found = self.env['hd.cc.order.wizard'].get_recent_confirmed_order(
            self.counterparty.id, self.delivery_point.id, self.company.id,
        )
        self.assertFalse(found)

    def test_respects_before_date_boundary(self):
        self.make_confirmed_order(date.today() - timedelta(days=2))

        found = self.env['hd.cc.order.wizard'].get_recent_confirmed_order(
            self.counterparty.id, self.delivery_point.id, self.company.id,
            before_date=date.today() - timedelta(days=5),
        )
        self.assertFalse(found)
