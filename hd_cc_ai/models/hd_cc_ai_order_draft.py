import json
import logging
from collections import defaultdict
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools.ai_order_extractor import AnthropicOrderExtractor, BedrockOrderExtractor, StubOrderExtractor
from ..tools.order_matching import (
    CONFIDENCE_LOW, LLM_UNSURE_CONFIDENCE, Candidate, Vote, alias_confidence, annotate_transcript,
    apply_local_precedence, combine_votes, dominant_alias, fuzzy_score, mention_asr_confidence, strip_asr_marks,
    quantity_anomaly_score, score_product_mention, unit_is_countable,
)

logger = logging.getLogger(__name__)

DEFAULT_TZ = 'Europe/Kyiv'

MAX_COMMITMENT_DAYS_AHEAD = 14

STATE_SELECTION = [
    ('new', 'New'),
    ('extracting', 'Extracting'),
    ('matched', 'Matched'),
    ('needs_review', 'Needs Review'),
    ('order_created', 'Order Created'),
    ('rejected', 'Rejected'),
]

ACCOUNTING_TYPE_SELECTION = [
    ('regulated', 'reg.'),
    ('management', 'mgmt.'),
]


class HdCcAiOrderDraft(models.Model):
    _name = 'hd.cc.ai.order.draft'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'AI Order Draft'
    _order = 'id desc'

    recording_id = fields.Many2one(
        'asterisk_plus.recording', required=True, ondelete='cascade', readonly=True, index=True)
    call_id = fields.Many2one('asterisk_plus.call', related='recording_id.call', store=True, readonly=True)
    calling_number = fields.Char(related='recording_id.calling_number', store=True, readonly=True)
    transcript = fields.Html(related='recording_id.transcript', readonly=True)

    state = fields.Selection(STATE_SELECTION, default='new', tracking=True, readonly=True)
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self._default_company_id(),
        help='Taken from the resolved delivery point (hd_dp_company_id) when it has one; '
             'otherwise the "AI Drafts Default Company" setting, else the current company.')

    llm_raw_response = fields.Text(readonly=True)
    llm_notes = fields.Text(readonly=True)
    extractor_impl_used = fields.Char(readonly=True)
    llm_calls = fields.Integer(readonly=True)
    llm_input_tokens = fields.Integer(readonly=True)
    llm_output_tokens = fields.Integer(readonly=True)

    counterparty_name_heard = fields.Char(readonly=True)
    delivery_point_hint = fields.Char(readonly=True)
    commitment_date_text = fields.Char(readonly=True)

    partner_id = fields.Many2one('res.partner', string='Counterparty', domain="[('type', '=', 'counterparty')]")
    counterparty_confidence = fields.Float(readonly=True)

    delivery_point_id = fields.Many2one(
        'res.partner', string='Delivery point', domain="[('type', '=', 'delivery_point')]")
    delivery_point_confidence = fields.Float(readonly=True)

    department_id = fields.Many2one(
        'hr.department', compute='_compute_department_id', store=True, readonly=True)
    accounting_type = fields.Selection(ACCOUNTING_TYPE_SELECTION, default='regulated')

    commitment_date = fields.Date()
    commitment_date_confidence = fields.Float(readonly=True)

    line_ids = fields.One2many('hd.cc.ai.order.draft.line', 'draft_id')

    overall_confidence = fields.Float(
        compute='_compute_overall_confidence', store=True,
        group_operator='avg',  # a sum of confidences means nothing in a grouped list
        help='Minimum of all field confidences. Display/sort only — never used '
             'as the auto-approve gate, which is evaluated per field.')

    order_wizard_id = fields.Many2one('hd.cc.order.wizard', readonly=True)
    existing_order_id = fields.Many2one(
        'hd.cc.order.wizard', compute='_compute_existing_order_id',
        help='An order already placed for this delivery point, date and accounting type. '
             'A second one can\'t be created -- the draft can only be added to it or '
             'replace its quantities.')
    rejection_reason = fields.Text()

    responsible_user_id = fields.Many2one(
        'res.users', compute='_compute_responsible_user_id', store=True, readonly=True)

    _sql_constraints = [
        ('unique_recording', 'UNIQUE(recording_id)', 'A draft already exists for this recording.'),
    ]

    def _compute_display_name(self):
        for rec in self:
            rec.display_name = _('AI Draft #%s') % rec.id

    @api.model
    def _default_company_id(self):
        company = self.env['asterisk_plus.settings'].sudo().get_param('ai_default_company_id')
        return company or self.env.company

    def _today(self):
        tz = self.env.context.get('tz') or self.env.user.tz or DEFAULT_TZ
        return fields.Date.context_today(self.with_context(tz=tz))

    @api.depends('state', 'partner_id', 'company_id', 'delivery_point_id', 'commitment_date', 'accounting_type')
    def _compute_existing_order_id(self):
        for rec in self:
            if rec.state in ('order_created', 'rejected') or not rec.id:
                rec.existing_order_id = False
            else:
                rec.existing_order_id = rec._find_existing_order()

    @api.depends('delivery_point_id')
    def _compute_department_id(self):
        for rec in self:
            rec.department_id = rec.delivery_point_id.hd_dp_department_id

    @api.depends('department_id')
    def _compute_responsible_user_id(self):
        fallback_user = self.env['asterisk_plus.settings'].sudo().get_param('ai_fallback_responsible_user_id')
        fallback_user = fallback_user or self.env['res.users']
        for rec in self:
            manager_user = rec.department_id.manager_id.user_id
            rec.responsible_user_id = manager_user or fallback_user

    @api.depends('counterparty_confidence', 'delivery_point_confidence',
                 'commitment_date_confidence', 'line_ids.line_confidence')
    def _compute_overall_confidence(self):
        for rec in self:
            values = [rec.counterparty_confidence, rec.delivery_point_confidence, rec.commitment_date_confidence]
            values += rec.line_ids.mapped('line_confidence')
            rec.overall_confidence = min(values) if values else 0.0

    @api.model
    def create_from_recording(self, recording):
        existing = self.search([('recording_id', '=', recording.id)], limit=1)
        if existing:
            return existing
        draft = self.create({'recording_id': recording.id})
        draft.action_extract()
        return draft

    def _get_extractor(self):
        self.ensure_one()
        override = self.env.context.get('ai_extractor_override')
        if override is not None:
            return override
        settings = self.env['asterisk_plus.settings'].sudo()
        impl = settings.get_param('ai_extractor_impl')
        if impl == 'stub':
            return StubOrderExtractor()
        if impl == 'anthropic':
            return AnthropicOrderExtractor(
                model_id=settings.get_param('ai_anthropic_model_id'),
                api_key=settings.get_param('ai_anthropic_api_key'),
            )
        return BedrockOrderExtractor(
            region=settings.get_param('ai_bedrock_region') or settings.get_param('aws_transcribe_region'),
            model_id=settings.get_param('ai_bedrock_model_id'),
            access_key=settings.get_param('aws_iam_user_access_key'),
            secret_key=settings.get_param('aws_iam_user_secret_key'),
            fallback_model_id=settings.get_param('ai_bedrock_fallback_model_id'),
        )

    def _record_llm_usage(self, extractor):
        """Add the tokens the extractor spent to this draft -- the raw data
        for the cost-per-voicemail figure.
        """
        self.ensure_one()
        usage, extractor.usage = getattr(extractor, 'usage', None) or [], []
        if usage:
            self.write({
                'llm_calls': self.llm_calls + len(usage),
                'llm_input_tokens': self.llm_input_tokens + sum(u['input_tokens'] for u in usage),
                'llm_output_tokens': self.llm_output_tokens + sum(u['output_tokens'] for u in usage),
            })

    def _asr_words(self):
        self.ensure_one()
        try:
            return json.loads(self.recording_id.asr_words or '[]')
        except ValueError:
            return []

    def _asr_threshold(self):
        return float(self.env['asterisk_plus.settings'].sudo().get_param('ai_asr_min_word_confidence') or 0.6)

    def _transcript_as_text(self):
        """Plain transcript for the LLM, with the words AWS Transcribe was
        unsure of marked [?] -- so the model knows which ones to doubt.
        """
        self.ensure_one()
        if not self.transcript:
            return ''
        from odoo.tools import html2plaintext
        return annotate_transcript(html2plaintext(self.transcript), self._asr_words(), self._asr_threshold())

    def action_extract(self):
        self.ensure_one()
        if self.state not in ('new', 'needs_review', 'rejected'):
            raise UserError(_('Cannot (re-)extract from state %s.') % self.state)
        self.state = 'extracting'

        try:
            extractor = self._get_extractor()
            self.extractor_impl_used = type(extractor).__name__
            try:
                raw = extractor.extract(
                    self._transcript_as_text(),
                    context={'reference_date': self._today()},
                )
            finally:
                self._record_llm_usage(extractor)
            self._apply_raw_extraction(raw)
            self._deterministic_match()
        except Exception as e:
            logger.exception('AI extraction failed for draft %s', self.id)
            self.llm_notes = ((self.llm_notes or '') + '\nExtraction error: %s' % e).strip()
            self.state = 'needs_review'
            self._notify_responsible()
            return

        if self._auto_approve_eligible():
            self.state = 'matched'
        else:
            self.state = 'needs_review'
            self._notify_responsible()

    def _apply_raw_extraction(self, raw):
        self.ensure_one()
        raw = raw or {}
        self.llm_raw_response = json.dumps(raw, ensure_ascii=False)
        self.counterparty_name_heard = raw.get('counterparty_name_heard')
        self.delivery_point_hint = raw.get('delivery_point_hint')
        self.commitment_date_text = raw.get('commitment_date_text')
        self.llm_notes = raw.get('notes')

        commitment_date = False
        if raw.get('commitment_date_iso'):
            try:
                commitment_date = fields.Date.from_string(raw['commitment_date_iso'])
            except ValueError:
                commitment_date = False
        self.commitment_date = commitment_date
        today = self._today()
        if commitment_date and today <= commitment_date <= today + timedelta(days=MAX_COMMITMENT_DAYS_AHEAD):
            self.commitment_date_confidence = 1.0
        else:
            self.commitment_date_confidence = 0.0
            if commitment_date:
                self.llm_notes = '\n'.join(filter(None, [
                    self.llm_notes,
                    _('Resolved commitment date %s is outside [today, today + %s days].')
                    % (commitment_date, MAX_COMMITMENT_DAYS_AHEAD),
                ]))

        self.line_ids.unlink()
        asr_words = self._asr_words()
        line_vals = []
        for product_line in raw.get('product_lines') or []:
            mention = strip_asr_marks(product_line.get('mention'))
            line_vals.append((0, 0, {
                'mention_text': mention,
                'product_text': strip_asr_marks(product_line.get('product_text')),
                'qty_heard': product_line.get('quantity') or 0.0,
                'unit_heard': product_line.get('unit'),
                'qty_final': product_line.get('quantity') or 0.0,
                'asr_confidence': mention_asr_confidence(mention, asr_words) or 0.0,
            }))
        if line_vals:
            self.line_ids = line_vals

    def _deterministic_match(self):
        self.ensure_one()
        self._match_counterparty_and_delivery_point()

        if not (self.partner_id and self.delivery_point_id and self.commitment_date):
            return

        contract = self.env['hd.cc.order.wizard']._get_contract(
            self.company_id.id, self.partner_id.id, self.delivery_point_id.id,
            self.commitment_date, self.accounting_type,
        )
        if not contract:
            return

        candidate_lines = self.env['hd.cc.gln.product'].get_lines_for_order(
            self.partner_id.id, self.delivery_point_id.id, contract, self.company_id.id, self.commitment_date,
        )
        candidate_lines = candidate_lines.filtered(
            lambda cl: cl.gln_product_id.counterparty_id == self.partner_id
            and cl.gln_product_id.company_id == self.company_id
        )
        recent_order = self.env['hd.cc.order.wizard'].get_recent_confirmed_order(
            self.partner_id.id, self.delivery_point_id.id, self.company_id.id, before_date=self.commitment_date,
        )
        recent_qty_by_product = {}
        for order_line in recent_order.sale_order_wizard_lines:
            qty = order_line.product_uom_qty + order_line.product_uom_qty_2nd + order_line.product_uom_qty_3rd
            if qty:
                recent_qty_by_product[order_line.product_template_id.id] = qty
        recent_products = self.env['product.template'].browse(recent_qty_by_product)

        candidates = [Candidate(key=cl.id, name=cl.product_id.name) for cl in candidate_lines]
        candidates_by_key = {cl.id: cl for cl in candidate_lines}
        candidates_by_product = {cl.product_id.id: cl for cl in candidate_lines}
        corroborated_keys = {
            cl.id for cl in candidate_lines if cl.product_id in recent_products
        }
        settings = self.env['asterisk_plus.settings'].sudo()
        high_score = settings.get_param('ai_fuzzy_high_score') or 92.0
        anomaly_ratio = settings.get_param('ai_qty_anomaly_ratio') or 0.75
        llm_weight = float(settings.get_param('ai_llm_choice_confidence') or 0.6)
        llm_choices = self._llm_product_choices(candidate_lines)
        Alias = self.env['hd.cc.ai.product.alias']

        for index, line in enumerate(self.line_ids):
            match_text = line.product_text or line.mention_text or ''
            votes = []

            match = score_product_mention(
                match_text, candidates, corroborated_keys, high_score_threshold=float(high_score))
            if match.best_candidate_key is not None and match.product_match_confidence > CONFIDENCE_LOW:
                votes.append(Vote('fuzzy', match.best_candidate_key, match.product_match_confidence,
                                  '%.0f%%%s' % (match.best_score, ', in history' if match.corroborated else '')))

            llm_choice = llm_choices.get(index) or {}
            llm_candidate = candidates_by_key.get(self._as_int(llm_choice.get('candidate_id')))
            if llm_candidate and llm_choice.get('certainty', 'high') == 'high':
                votes.append(Vote('llm', llm_candidate.id, llm_weight, llm_choice.get('reason') or ''))
            elif llm_candidate:
                votes.append(Vote('llm_unsure', llm_candidate.id, LLM_UNSURE_CONFIDENCE,
                                  llm_choice.get('reason') or '', supports=False))

            if candidates:
                for level, counts in Alias.counts_by_level(
                        self.delivery_point_id, self.company_id, match_text).items():
                    dominant = dominant_alias(counts)
                    if dominant and dominant[0] in candidates_by_product:
                        product_id, count = dominant
                        votes.append(Vote('alias:%s' % level, candidates_by_product[product_id].id,
                                          alias_confidence(count, level), '%gx' % count))

            votes, overridden = apply_local_precedence(votes)
            combined = combine_votes(votes)
            if combined.key is not None:
                key, match_confidence = combined.key, combined.confidence
            else:
                key = (max(combined.weight, key=combined.weight.get) if combined.weight
                       else match.best_candidate_key)
                match_confidence = CONFIDENCE_LOW if key is not None else 0.0
            matched_candidate = candidates_by_key.get(key)

            fuzzy_ranking = sorted(
                ((c, self._fuzzy_score(match_text, c.name)) for c in candidates),
                key=lambda pair: pair[1], reverse=True,
            )
            history_qty = recent_qty_by_product.get(matched_candidate.product_id.id) if matched_candidate else None
            anomaly = quantity_anomaly_score(line.qty_heard, history_qty, anomaly_ratio=float(anomaly_ratio))
            unit_mismatch = not unit_is_countable(
                line.unit_heard, matched_candidate.product_unit_id.name if matched_candidate else None)

            line.write({
                'product_id': matched_candidate.product_id.id if matched_candidate else False,
                'candidate_summary': ', '.join('%s (%.0f%%)' % (c.name, s) for c, s in fuzzy_ranking[:3]),
                'product_match_score': dict((c.key, s) for c, s in fuzzy_ranking).get(key, 0.0),
                'product_match_confidence': match_confidence,
                'llm_choice_product_id': llm_candidate.product_id.id if llm_candidate else False,
                'llm_choice_certainty': llm_choice.get('certainty', 'high') if llm_candidate else False,
                'llm_choice_reason': llm_choice.get('reason') or False,
                'evidence_summary': self._format_evidence(
                    votes, overridden, combined, match_confidence, candidates_by_key,
                    llm_note=self._llm_no_vote_note(llm_choice) if llm_choice and not llm_candidate else None),
                'qty_history_reference': history_qty or 0.0,
                'qty_anomaly_score': anomaly,
                'unit_mismatch': unit_mismatch,
            })

    def _llm_product_choices(self, candidate_lines):
        """Ask the extractor to pick, for every line, one product of this
        delivery point's assortment. Best effort: a failure here costs the
        LLM's votes, never the draft.
        """
        self.ensure_one()
        settings = self.env['asterisk_plus.settings'].sudo()
        if not (settings.get_param('ai_llm_product_choice') and self.line_ids and candidate_lines):
            return {}
        lines = [{
            'line': index,
            'mention': line.mention_text or '',
            'product_text': line.product_text or line.mention_text or '',
        } for index, line in enumerate(self.line_ids)]
        candidates = [{'id': cl.id, 'name': cl.product_id.name} for cl in candidate_lines]
        extractor = self._get_extractor()
        try:
            return extractor.select_products(lines, candidates, self._transcript_as_text()) or {}
        except Exception:
            logger.exception('LLM product choice failed for draft %s', self.id)
            return {}
        finally:
            self._record_llm_usage(extractor)

    @staticmethod
    def _as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _llm_no_vote_note(llm_choice):
        """Why an answered LLM choice cast no vote: it abstained, or it named
        something outside the assortment (which is discarded, never trusted).
        """
        reason = llm_choice.get('reason') or _('no reason given')
        if llm_choice.get('candidate_id') in (None, False, ''):
            return _('LLM -> no choice (%s)') % reason
        return _('LLM -> %s is not in this assortment, ignored (%s)') % (llm_choice['candidate_id'], reason)

    @staticmethod
    def _format_evidence(votes, overridden, combined, final_confidence, candidates_by_key, llm_note=None):
        def name(key):
            return candidates_by_key[key].product_id.name

        labels = {
            'fuzzy': _('fuzzy + history'),
            'llm': _('LLM'),
            'llm_unsure': _('LLM, unsure (counts only against others)'),
            'alias:delivery_point': _('alias, this delivery point'),
            'alias:counterparty': _('alias, same client'),
            'alias:company': _('alias, other clients'),
        }
        rows = ['%s -> %s %.2f%s' % (labels[v.source], name(v.key), v.confidence,
                                     ' (%s)' % v.detail if v.detail else '') for v in votes]
        rows += [_('%s -> %s, overridden by this delivery point\'s confirmations')
                 % (labels[v.source], name(v.key)) for v in overridden]
        if llm_note:
            rows.append(llm_note)
        if combined.key is None:
            rows.append(_('= no evidence, best guess preselected (%.2f)') % final_confidence)
        else:
            result = '= %s %.2f' % (name(combined.key), combined.support[combined.key])
            if combined.conflict:
                rivals = ', '.join('%s %.2f' % (name(k), s) for k, s in combined.weight.items() if k != combined.key)
                result += _(' | conflicts with %s -> %.2f') % (rivals, final_confidence)
            rows.append(result)
        return '\n'.join(rows)

    @staticmethod
    def _fuzzy_score(mention, name):
        return fuzzy_score(mention, name)

    def _match_counterparty_and_delivery_point(self):
        self.ensure_one()
        if not self.calling_number:
            self.counterparty_confidence = 0.0
            self.delivery_point_confidence = 0.0
            return

        phone_recs = self.env['hd.cc.partner.phone'].search([('value', '=', self.calling_number)])
        counterparty = self.env['res.partner']
        if len(phone_recs) == 1:
            partner = phone_recs.partner_id
            if partner.type == 'counterparty':
                counterparty = partner
            elif partner.type == 'delivery_point':
                counterparty = partner.parent_id

        if counterparty:
            self.partner_id = counterparty.id
            self.counterparty_confidence = 1.0
        else:
            self.counterparty_confidence = 0.0
            self.delivery_point_confidence = 0.0
            return

        matched_dp = self.env['res.partner']
        if len(phone_recs) == 1 and phone_recs.partner_id.type == 'delivery_point':
            matched_dp = phone_recs.partner_id
        else:
            delivery_points = self.env['res.partner'].search([
                ('type', '=', 'delivery_point'),
                ('parent_id', '=', counterparty.id),
                ('hd_dp_relevance', '=', True),
                ('active', '=', True),
            ])
            if len(delivery_points) > 1:
                delivery_points = delivery_points.filtered(
                    lambda dp: not dp.hd_dp_company_id or dp.hd_dp_company_id == self.company_id)
            if len(delivery_points) == 1:
                matched_dp = delivery_points

        if matched_dp:
            self.delivery_point_id = matched_dp.id
            self.delivery_point_confidence = 1.0
            if matched_dp.hd_dp_company_id:
                self.company_id = matched_dp.hd_dp_company_id
            accounting_form = matched_dp.hd_dp_accounting_form or 'regulated'
            valid_types = dict(ACCOUNTING_TYPE_SELECTION)
            self.accounting_type = accounting_form if accounting_form in valid_types else False
        else:
            self.delivery_point_confidence = 0.0

        if not self.commitment_date:
            self.commitment_date_confidence = 0.0

    def _auto_approve_eligible(self):
        self.ensure_one()
        threshold = float(self.env['asterisk_plus.settings'].sudo().get_param('ai_min_confidence') or 0.8)
        if not self.line_ids:
            return False
        header_ok = (
            bool(self.accounting_type)
            and self.counterparty_confidence >= threshold
            and self.delivery_point_confidence >= threshold
            and self.commitment_date_confidence >= threshold
        )
        lines_ok = all(line.line_confidence >= threshold for line in self.line_ids)
        return header_ok and lines_ok

    def _check_can_place_order(self):
        """Everything an order needs before this draft may touch one -- new
        or existing. The business-rule half is the same checks, in the same
        order, as hd.cc.caller.wizard.open_sale_order(): an order coming from
        a voicemail is still just an order.
        """
        self.ensure_one()
        if self.state not in ('matched', 'needs_review'):
            raise UserError(_('Draft must be matched or under review to confirm.'))
        if not (self.partner_id and self.delivery_point_id and self.commitment_date):
            raise UserError(_('Counterparty, delivery point and commitment date are required.'))
        if not self.env.user.tz:
            raise UserError(_('User "%s" has no timezone set -- orders cannot be generated on '
                              'their behalf.') % self.env.user.name)

        if not self.accounting_type:
            raise UserError(_('No accounting type.'))
        if (self.company_id in self.partner_id.hd_cc_company_for_regl_acc_type_blocked_ids
                and self.accounting_type == 'regulated'):
            raise UserError(_('Regulated accounting type is blocked for this client.'))
        if self.env['hd.cc.blocked.counterparty'].check_blocked(self.company_id.id, self.partner_id.id):
            raise UserError(_('Counterparty is blocked for this company.'))
        if self.env['hd.cc.blocked.delivery.point'].check_blocked(self.company_id.id, self.delivery_point_id.id):
            raise UserError(_('Delivery point is blocked for this company.'))
        if self.env['hd.cc.renamed.counterparty'].get_counterparty_for_replace(
                self.company_id.id, self.partner_id.id, self.delivery_point_id.id):
            self.message_post(body=_('Counterparty has a pending rename; needs manual confirmation.'))
            raise UserError(_('Counterparty rename pending — cannot auto-confirm.'))

    def _find_existing_order(self):
        """The order open_sale_order() would open instead of creating a new
        one: same counterparty / company / delivery point / date / accounting
        type, not canceled.
        """
        self.ensure_one()
        if not (self.partner_id and self.delivery_point_id and self.commitment_date and self.accounting_type):
            return self.env['hd.cc.order.wizard']
        return self.env['hd.cc.order.wizard'].search([
            ('partner_id', '=', self.partner_id.id),
            ('company_id', '=', self.company_id.id),
            ('partner_shipping_id', '=', self.delivery_point_id.id),
            ('commitment_date', '=', self.commitment_date),
            ('accounting_type', '=', self.accounting_type),
            ('order_state', '!=', 'canceled'),
        ], order='order_date desc', limit=1)

    def _apply_lines_to_order(self, order, mode):
        """Write this draft's quantities onto `order`'s generated lines."""
        product_lines = self.line_ids.filtered('product_id')
        qty_by_product = defaultdict(float)
        for line in product_lines:
            qty_by_product[line.product_id] += line.qty_final
        placed_products = self.env['product.template']
        for product, qty in qty_by_product.items():
            order_line = order.sale_order_wizard_lines.filtered(lambda l: l.product_template_id == product)[:1]
            if order_line:
                if mode == 'add':
                    qty += order_line.product_uom_qty
                order.update_line_amount(
                    order_line, qty, order_line.product_uom_qty_2nd, order_line.product_uom_qty_3rd)
                placed_products |= product
            else:
                self.message_post(
                    body=_('Product "%s" is not available for this delivery point at order time.')
                    % product.display_name)

        Alias = self.env['hd.cc.ai.product.alias'].sudo()
        for line in product_lines.filtered(lambda l: l.product_id in placed_products):
            Alias.register_confirmation(
                self.delivery_point_id.id, line.product_text or line.mention_text, line.product_id.id,
                company_id=self.company_id.id,
                by_operator=not self.env.context.get('ai_auto_confirm'))

    def action_confirm(self):
        self.ensure_one()
        self._check_can_place_order()

        existing = self._find_existing_order()
        if existing:
            raise UserError(_('Order %s already exists for this delivery point on %s -- use "Add to '
                              'existing order" or "Replace quantities" instead.')
                            % (existing.cc_number, self.commitment_date))

        vals = {
            'partner_id': self.partner_id.id,
            'company_id': self.company_id.id,
            'department_id': self.department_id.id,
            'partner_shipping_id': self.delivery_point_id.id,
            'commitment_date': self.commitment_date,
            'accounting_type': self.accounting_type,
        }
        order = self.env['hd.cc.order.wizard'].with_context(skip_type_validation=True).create(vals)
        order._generate_order_lines()
        self._apply_lines_to_order(order, mode='set')

        self.write({'order_wizard_id': order.id, 'state': 'order_created'})
        return order

    def action_add_to_existing_order(self):
        """Client called again with more: add the draft's quantities to the order."""
        return self._merge_into_existing_order(mode='add')

    def action_replace_in_existing_order(self):
        """Client restated the order: the draft's quantities replace the
        order's for the products it mentions; other products stay untouched.
        """
        return self._merge_into_existing_order(mode='set')

    def _merge_into_existing_order(self, mode):
        self.ensure_one()
        self._check_can_place_order()
        order = self._find_existing_order()
        if not order:
            raise UserError(_('There is no existing order for this delivery point on %s.') % self.commitment_date)
        if not order.sale_order_wizard_lines:
            order._generate_order_lines()
        self._apply_lines_to_order(order, mode=mode)
        order.message_post(body=_('Products %s from AI voicemail draft #%s.') % (
            _('added') if mode == 'add' else _('replaced'), self.id))

        self.write({'order_wizard_id': order.id, 'state': 'order_created'})
        return order

    def action_reject(self, reason=None):
        for rec in self:
            rec.write({'state': 'rejected', 'rejection_reason': reason or rec.rejection_reason})

    def _notify_responsible(self):
        self.ensure_one()
        user = self.responsible_user_id
        if not user:
            logger.warning('AI order draft %s needs review but no responsible user resolved.', self.id)
            return

        settings = self.env['asterisk_plus.settings'].sudo()
        settings.odoopbx_notify(
            _('AI order draft needs review (%s)') % (self.calling_number or ''),
            title=_('AI Order Draft'), notify_uid=user.id,
        )
        self.env['bus.bus']._sendone(
            'odoopbx_actions_{}'.format(user.id), 'open_record',
            {'model': 'hd.cc.ai.order.draft', 'res_id': self.id, 'view_id': False, 'context': {}},
        )
        self.activity_schedule(
            'mail.mail_activity_data_todo', user_id=user.id,
            summary=_('Review AI order draft'),
            note=_('Low-confidence voicemail order extraction needs manual review.'),
        )

    @api.model
    def _cron_confirm_matched_drafts(self):
        drafts = self.search([('state', '=', 'matched')])
        if not drafts:
            return
        order_user = self.env['asterisk_plus.settings'].sudo().get_param('ai_order_user_id') or self.env.user
        for draft in drafts:
            try:
                with self.env.cr.savepoint():
                    order = draft.with_user(order_user).with_company(draft.company_id).with_context(
                        ai_auto_confirm=True).action_confirm()
                    order.message_post(body=_('Order auto-created by AI from voicemail draft #%s.') % draft.id)
            except Exception as e:
                logger.exception('Auto-confirm failed for AI order draft %s', draft.id)
                draft.write({
                    'state': 'needs_review',
                    'llm_notes': '\n'.join(filter(None, [draft.llm_notes, _('Auto-confirm failed: %s') % e])),
                })
                draft._notify_responsible()
