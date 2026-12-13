"""phrase_key now drops generic words ("сірий хліб" and "сірий" share the
key "сір"), so stored keys are recomputed. Aliases that collapse onto the
same (delivery point, key, product) are merged first -- their counts added
up -- or the recompute would violate the unique constraint.
"""
from collections import defaultdict

from odoo import SUPERUSER_ID, api

from odoo.addons.hd_cc_ai.tools.order_matching import phrase_key


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Alias = env['hd.cc.ai.product.alias']

    groups = defaultdict(list)
    for alias in Alias.search([], order='id'):
        groups[(alias.delivery_point_id.id, phrase_key(alias.phrase), alias.product_id.id)].append(alias)

    for aliases in groups.values():
        keep, duplicates = aliases[0], aliases[1:]
        if duplicates:
            everyone = keep + Alias.concat(*duplicates)
            keep.write({
                'confirmed_count': sum(everyone.mapped('confirmed_count')),
                'auto_confirmed_count': sum(everyone.mapped('auto_confirmed_count')),
                'last_confirmed_date': max(filter(None, everyone.mapped('last_confirmed_date')), default=False),
            })
            Alias.concat(*duplicates).unlink()

    remaining = Alias.search([])
    env.add_to_compute(Alias._fields['phrase_key'], remaining)
    remaining.flush_recordset(['phrase_key'])
