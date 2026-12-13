import json
from datetime import date, timedelta
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import tagged

from ..tools.ai_order_extractor import StubOrderExtractor
from .common import HdCcAiCommon


@tagged('post_install', '-at_install')
class TestAiOrderDraftFlow(HdCcAiCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.call = cls.env['asterisk_plus.call'].create({
            'calling_number': '+380631112233',
            'called_number': '0800300000',
        })
        cls.recording = cls.env['asterisk_plus.recording'].create({
            'call': cls.call.id,
            'transcript': '<p><b>Speaker 1:</b> Добрий день, це магазин, замовляємо на завтра.</p>',
        })

    def _draft_with_fixture(self, fixture):
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self.recording.id})
        draft.with_context(ai_extractor_override=StubOrderExtractor(fixture=fixture)).action_extract()
        return draft

    def test_product_matching_skipped_without_a_contract(self):
        """A real hd.cc.order.wizard can never be placed without a resolved
        contract/pricelist (_post_save() itself demotes a contract-less
        order back to draft) -- so a draft with no contract must not
        pretend to match products either. Confirmed regression: this used
        to silently run full candidate matching anyway via a fallback path,
        which could report a false "needs_review due to ambiguity" success
        that was actually just this early-out never firing.
        """
        self.make_gln_candidate('Бородинський')  # candidate list exists, but no contract links to it
        draft = self._draft_with_fixture({
            'commitment_date_iso': (date.today() + timedelta(days=1)).isoformat(),
            'product_lines': [
                {'mention': '2 Бородинський', 'product_text': 'Бородинський', 'quantity': 2, 'unit': 'шт'},
            ],
        })
        line = draft.line_ids
        self.assertFalse(line.product_id)
        self.assertEqual(line.product_match_score, 0)
        self.assertEqual(line.product_match_confidence, 0)

    def test_product_matching_runs_with_a_real_contract(self):
        self.make_contract()
        product = self.make_gln_candidate('Бородинський')
        draft = self._draft_with_fixture({
            'commitment_date_iso': (date.today() + timedelta(days=1)).isoformat(),
            'product_lines': [
                {'mention': '2 Бородинський', 'product_text': 'Бородинський', 'quantity': 2, 'unit': 'шт'},
            ],
        })
        self.assertEqual(len(draft.line_ids), 1)
        line = draft.line_ids
        self.assertEqual(line.product_id, product)
        self.assertGreater(line.product_match_score, 0)
        self.assertGreater(line.product_match_confidence, 0)

    def _new_recording(self):
        return self.env['asterisk_plus.recording'].create({
            'call': self.call.id, 'transcript': '<p>...</p>',
        })

    def _fixture_for(self, product_text, quantity=2, days_ahead=1):
        return {
            'commitment_date_iso': (date.today() + timedelta(days=days_ahead)).isoformat(),
            'product_lines': [
                {'mention': product_text, 'product_text': product_text, 'quantity': quantity, 'unit': 'шт'},
            ],
        }

    def _extract(self, fixture):
        """A fresh recording per draft -- unique_recording allows one each."""
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self._new_recording().id})
        draft.with_context(ai_extractor_override=StubOrderExtractor(fixture=fixture)).action_extract()
        return draft

    def _manual_draft(self, days_ahead=1, state='needs_review'):
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self._new_recording().id})
        draft.write({
            'partner_id': self.counterparty.id,
            'delivery_point_id': self.delivery_point.id,
            'commitment_date': date.today() + timedelta(days=days_ahead),
            'state': state,
        })
        return draft

    @staticmethod
    def _confidence_report(draft):
        return 'header cp=%s dp=%s date=%s acc=%s | lines %s | notes %s' % (
            draft.counterparty_confidence, draft.delivery_point_confidence,
            draft.commitment_date_confidence, draft.accounting_type,
            [(l.product_id.name, l.product_match_confidence, l.qty_anomaly_score, l.unit_mismatch,
              l.line_confidence, l.candidate_summary) for l in draft.line_ids],
            draft.llm_notes)

    def _alias(self, phrase_key):
        return self.env['hd.cc.ai.product.alias'].search([
            ('delivery_point_id', '=', self.delivery_point.id), ('phrase_key', '=', phrase_key),
        ])

    def _orders_for(self, days_ahead):
        return self.env['hd.cc.order.wizard'].search([
            ('partner_shipping_id', '=', self.delivery_point.id),
            ('commitment_date', '=', date.today() + timedelta(days=days_ahead)),
        ])

    def test_alias_learns_from_confirmed_corrections_and_grows_confidence(self):
        """The whole point of learning: an ambiguous phrase ("сірий хліб",
        near-tied between two real candidates) gets corrected by an operator
        once, is remembered for this delivery point, and every later
        occurrence is resolved without help -- with confidence that never
        drops and grows as it keeps getting confirmed.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')  # keeps "сірий хліб" a genuine near-tie by wording alone

        draft1 = self._extract(self._fixture_for('сірий хліб', days_ahead=1))
        self.assertEqual(draft1.state, 'needs_review')
        self.assertFalse(self._alias('сір'))

        draft1.line_ids.product_id = borodinsky.id
        draft1.action_confirm()
        alias = self._alias('сір')
        self.assertEqual(len(alias), 1)
        self.assertEqual(alias.product_id, borodinsky)
        self.assertEqual(alias.confirmed_count, 1)

        confidences = []
        for days_ahead in (2, 3, 4):
            draft = self._extract(self._fixture_for('сірий хліб', days_ahead=days_ahead))
            self.assertEqual(draft.line_ids.product_id, borodinsky)
            self.assertEqual(draft.state, 'matched', self._confidence_report(draft))
            confidences.append(draft.line_ids.product_match_confidence)
            draft.action_confirm()

        self.assertEqual(self._alias('сір').confirmed_count, 4)
        self.assertEqual(confidences, sorted(confidences))
        self.assertGreater(confidences[-1], confidences[0])

    def test_inflected_phrase_reuses_the_learned_alias(self):
        """"сірого хліба" next time is the same phrase as "сірий хліб" --
        an exact-string lookup would never find what was learned.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')

        draft1 = self._extract(self._fixture_for('сірий хліб', days_ahead=1))
        draft1.line_ids.product_id = borodinsky.id
        draft1.action_confirm()

        draft2 = self._extract(self._fixture_for('сірого хліба', days_ahead=2))
        self.assertEqual(draft2.line_ids.product_id, borodinsky)
        self.assertIn('alias, this delivery point -> Бородинський', draft2.line_ids.evidence_summary)

    def _fixture_with_choice(self, product_text, choice, quantity=2, days_ahead=1):
        fixture = self._fixture_for(product_text, quantity=quantity, days_ahead=days_ahead)
        fixture['product_choices'] = {product_text: choice}
        return fixture

    def test_llm_picks_from_the_assortment_on_cold_start(self):
        """No history, no aliases: spelling alone can't tell "сірий хліб"
        from Бородинський/Дарницький, but the LLM knows "сірий" is the
        rye-wheat loaf. Its pick is preselected with a reason -- and still
        reviewed, one source is not enough to place an order.
        """
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        darnytsky = self.make_gln_candidate('Дарницький')

        draft = self._extract(self._fixture_with_choice('сірий хліб', 'Дарницький'))

        line = draft.line_ids
        self.assertEqual(line.product_id, darnytsky)
        self.assertEqual(line.llm_choice_product_id, darnytsky)
        self.assertAlmostEqual(line.product_match_confidence, 0.6)
        self.assertIn('LLM -> Дарницький', line.evidence_summary)
        self.assertEqual(draft.state, 'needs_review')

    def test_llm_choice_outside_the_assortment_is_ignored(self):
        """The LLM can only point at products this delivery point may order."""
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')

        draft = self._extract(self._fixture_with_choice('сірий хліб', 'Батон нарізний'))

        self.assertFalse(draft.line_ids.llm_choice_product_id)
        self.assertEqual(draft.line_ids.product_match_confidence, 0.35)  # spelling guess only
        self.assertIn('not in this assortment, ignored', draft.line_ids.evidence_summary)

    def test_misheard_name_is_not_trusted_and_the_llm_hunch_is_preselected(self):
        """The real voicemail, end to end: "три Дарницьких" transcribed as
        "трі днівських", from a client whose last order had both breads.
        Before: 0.80 on Бородинський (spelling of the ending + history).
        Now: history can't tell the two apart, so spelling casts no vote;
        the LLM's hedged "maybe Дарницький" is preselected as a guess.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        darnytsky = self.make_gln_candidate('Дарницький')
        self.make_confirmed_order(date.today(), [
            Command.create({'product_name': p.name, 'product_template_id': p.id,
                            'product_id': p.product_variant_id.id, 'product_uom_qty': qty})
            for p, qty in ((borodinsky, 2), (darnytsky, 3))
        ])

        draft = self._extract(self._fixture_with_choice(
            'днівський', {'name': 'Дарницький', 'certainty': 'low'}, quantity=3))

        line = draft.line_ids
        self.assertEqual(line.product_id, darnytsky)
        self.assertEqual(line.llm_choice_certainty, 'low')
        self.assertLessEqual(line.product_match_confidence, 0.35)
        self.assertIn('LLM, unsure', line.evidence_summary)
        self.assertEqual(draft.state, 'needs_review')

    def test_word_confidences_are_kept_from_the_transcription(self):
        from odoo.addons.asterisk_plus.models.recording import Recording as BaseRecording
        transcription = {'results': {'items': [
            {'type': 'pronunciation', 'alternatives': [{'content': 'трі', 'confidence': '0.71'}]},
            {'type': 'pronunciation', 'alternatives': [{'content': 'днівських', 'confidence': '0.41'}]},
            {'type': 'punctuation', 'alternatives': [{'content': '.', 'confidence': '0.0'}]},
        ]}}
        recording = self._new_recording()
        with patch.object(BaseRecording, '_download_transcription_from_s3', return_value=transcription):
            recording._download_transcription_from_s3()
        self.assertEqual(json.loads(recording.asr_words), [['трі', 0.71], ['днівських', 0.41]])

    def test_misheard_mention_is_never_auto_confirmed(self):
        """Exact name + an agreeing LLM is 0.84 -- normally auto-confirmed.
        But if Transcribe was unsure of that very word, the line goes to a
        human, and the LLM was shown which word was unsure.
        """
        class RecordingStub(StubOrderExtractor):
            seen = []

            def extract(self, transcript_text, context=None):
                self.seen.append(transcript_text)
                return super().extract(transcript_text, context)

        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        recording = self.env['asterisk_plus.recording'].create({
            'call': self.call.id,
            'transcript': '<p><b>Speaker 1:</b> три Бородинський. Дякую.</p>',
            'asr_words': json.dumps([['три', 0.95], ['Бородинський', 0.42], ['Дякую', 0.99]]),
        })
        fixture = self._fixture_for('Бородинський', quantity=3)
        fixture['product_lines'][0]['mention'] = 'три Бородинський[?]'
        fixture['product_choices'] = {'Бородинський': 'Бородинський'}
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': recording.id})
        stub = RecordingStub(fixture=fixture)
        draft.with_context(ai_extractor_override=stub).action_extract()

        line = draft.line_ids
        self.assertIn('Бородинський[?]', stub.seen[0])
        self.assertEqual(line.mention_text, 'три Бородинський')
        self.assertEqual(line.product_id, borodinsky)
        self.assertAlmostEqual(line.asr_confidence, 0.42)
        self.assertAlmostEqual(line.product_match_confidence, 0.84)
        self.assertLessEqual(line.line_confidence, 0.35)
        self.assertEqual(draft.state, 'needs_review')

    def test_llm_abstention_is_shown_with_its_reason(self):
        """Seen on the real model: with "три Дарницьких" ordered separately in
        the same message, it declined to map "сірий" to Дарницький. Casting
        no vote is right -- but the operator should see that, and why.
        """
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')

        draft = self._extract(self._fixture_with_choice('сірий хліб', None))

        line = draft.line_ids
        self.assertFalse(line.llm_choice_product_id)
        self.assertEqual(line.llm_choice_reason, 'stub: no choice')
        self.assertIn('LLM -> no choice (stub: no choice)', line.evidence_summary)

    def test_llm_agreeing_with_an_exact_name_is_enough(self):
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        draft = self._extract(self._fixture_with_choice('Бородинський', 'Бородинський'))
        self.assertEqual(draft.line_ids.product_id, borodinsky)
        self.assertEqual(draft.state, 'matched', self._confidence_report(draft))

    def test_llm_disagreeing_with_history_goes_to_review(self):
        """Purchase history (an order entered by an operator, so no alias
        was ever confirmed here) says one product, the LLM another.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')
        self.make_confirmed_order(date.today() + timedelta(days=1), [Command.create({
            'product_name': borodinsky.name,
            'product_template_id': borodinsky.id,
            'product_id': borodinsky.product_variant_id.id,
            'product_uom_qty': 2,
        })])

        draft = self._extract(self._fixture_with_choice('Бородинський', 'Дарницький', days_ahead=2))

        self.assertEqual(draft.line_ids.product_id, borodinsky)
        self.assertIn('conflicts with Дарницький', draft.line_ids.evidence_summary)
        self.assertEqual(draft.state, 'needs_review')

    def test_one_operator_correction_outweighs_the_llm_from_then_on(self):
        """The seed client's case: it calls Бородинський "сірий", the LLM
        keeps reading "сірий" as Дарницький. After one correction by an
        operator the next call goes through on its own -- the LLM's vote is
        shown but no longer disputes what this delivery point confirmed.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')

        first = self._extract(self._fixture_with_choice('сірий хліб', 'Дарницький', days_ahead=1))
        self.assertEqual(first.state, 'needs_review')
        first.line_ids.product_id = borodinsky.id
        first.action_confirm()

        second = self._extract(self._fixture_with_choice('сірий хліб', 'Дарницький', days_ahead=2))

        self.assertEqual(second.line_ids.product_id, borodinsky)
        self.assertIn('overridden', second.line_ids.evidence_summary)
        self.assertEqual(second.state, 'matched', self._confidence_report(second))

    def test_llm_token_usage_is_recorded_on_the_draft(self):
        """Both LLM calls (extraction, then the choice from the assortment)
        add up on the draft -- the data behind the cost-per-voicemail figure.
        """
        class CountingStub(StubOrderExtractor):
            def extract(self, transcript_text, context=None):
                self.usage.append({'input_tokens': 1000, 'output_tokens': 200})
                return super().extract(transcript_text, context)

            def select_products(self, lines, candidates, transcript_text=''):
                self.usage.append({'input_tokens': 500, 'output_tokens': 100})
                return super().select_products(lines, candidates, transcript_text)

        self.make_contract()
        self.make_gln_candidate('Бородинський')
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self._new_recording().id})
        draft.with_context(ai_extractor_override=CountingStub(
            fixture=self._fixture_with_choice('Бородинський', 'Бородинський'))).action_extract()

        self.assertEqual((draft.llm_calls, draft.llm_input_tokens, draft.llm_output_tokens), (2, 1500, 300))

    def test_llm_product_choice_can_be_switched_off(self):
        self.env['asterisk_plus.settings'].set_param('ai_llm_product_choice', False)
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        self.make_gln_candidate('Дарницький')
        draft = self._extract(self._fixture_with_choice('сірий хліб', 'Дарницький'))
        self.assertFalse(draft.line_ids.llm_choice_product_id)

    def _other_client_delivery_point(self, name='AI Other Client'):
        other = self.env['res.partner'].create({'name': name, 'type': 'counterparty'})
        return self.env['res.partner'].create({
            'name': '%s DP' % name, 'type': 'delivery_point', 'parent_id': other.id,
            'hd_dp_relevance': True, 'active': True,
        })

    def test_alias_counts_are_split_into_disjoint_levels(self):
        borodinsky = self.env['product.template'].create({'name': 'Бородинський'})
        darnytsky = self.env['product.template'].create({'name': 'Дарницький'})
        same_client_dp = self.env['res.partner'].create({
            'name': 'AI Test DP 2', 'type': 'delivery_point', 'parent_id': self.counterparty.id,
        })
        other_client_dp = self._other_client_delivery_point()
        other_company = self.env['res.company'].create({'name': 'AI Test Company 2'})
        Alias = self.env['hd.cc.ai.product.alias']
        for dp, product, count, company in (
                (self.delivery_point, borodinsky, 3, self.company),
                (same_client_dp, darnytsky, 2, self.company),
                (other_client_dp, borodinsky, 5, self.company),
                (other_client_dp, darnytsky, 7, other_company)):  # another company: never counted
            Alias.create({'delivery_point_id': dp.id, 'phrase': 'кирпичик житній', 'product_id': product.id,
                          'confirmed_count': count, 'company_id': company.id})

        counts = Alias.counts_by_level(self.delivery_point, self.company, 'кирпичика житнього')

        self.assertEqual(counts, {
            'delivery_point': {borodinsky.id: 3},
            'counterparty': {darnytsky.id: 2},
            'company': {borodinsky.id: 5},
        })

    def test_new_delivery_point_learns_from_other_clients_and_the_llm(self):
        """Cold start at this delivery point, but five confirmations at another
        client already say "кирпичик житній" is Дарницький (0.60) and the LLM
        reads it the same way (0.60): two independent sources agreeing are
        enough -- 1 - 0.4 * 0.4 = 0.84 -- where neither alone was.
        """
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        darnytsky = self.make_gln_candidate('Дарницький')
        self.env['hd.cc.ai.product.alias'].create({
            'delivery_point_id': self._other_client_delivery_point().id, 'phrase': 'кирпичик житній',
            'product_id': darnytsky.id, 'confirmed_count': 5, 'company_id': self.company.id,
        })

        draft = self._extract(self._fixture_with_choice('кирпичик житній', 'Дарницький'))

        line = draft.line_ids
        self.assertEqual(line.product_id, darnytsky)
        self.assertAlmostEqual(line.product_match_confidence, 0.84)
        self.assertIn('alias, other clients -> Дарницький', line.evidence_summary)
        self.assertEqual(draft.state, 'matched', self._confidence_report(draft))

    def test_auto_confirmation_teaches_at_half_weight(self):
        """An order the cron placed by itself is recorded apart from operator
        confirmations, so a guess can't reinforce itself at full weight.
        """
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        draft = self._extract(self._fixture_with_choice('Бородинський', 'Бородинський'))
        self.assertEqual(draft.state, 'matched', self._confidence_report(draft))

        self.env['hd.cc.ai.order.draft']._cron_confirm_matched_drafts()

        self.assertEqual(draft.state, 'order_created')
        alias = self._alias('бородинськ')
        self.assertEqual((alias.confirmed_count, alias.auto_confirmed_count), (0, 1))

    def test_operator_can_confirm_and_teaches_the_alias(self):
        """Operators only have read access to the learned table; confirming
        must still record the pairing (tests otherwise all run as superuser,
        which is exactly how this AccessError went unnoticed).
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        draft = self._extract(self._fixture_for('Бородинський', days_ahead=1))
        operator = self.make_operator()

        order = draft.with_user(operator).action_confirm()

        self.assertEqual(draft.state, 'order_created')
        self.assertEqual(draft.order_wizard_id, order)
        self.assertEqual(self._alias('бородинськ').product_id, borodinsky)

    def test_existing_order_for_the_same_day_blocks_a_duplicate(self):
        self.make_confirmed_order(date.today() + timedelta(days=1), order_state='draft')
        draft = self._manual_draft(days_ahead=1)
        with self.assertRaises(UserError):
            draft.action_confirm()
        self.assertEqual(len(self._orders_for(1)), 1)

    def test_accounting_type_follows_the_delivery_point(self):
        self.delivery_point.hd_dp_accounting_form = 'management'
        draft = self._extract({'commitment_date_iso': None, 'product_lines': []})
        self.assertEqual(draft.accounting_type, 'management')

    def test_accounting_form_the_order_cannot_take_is_not_guessed(self):
        self.delivery_point.hd_dp_accounting_form = 'indicative'
        draft = self._extract(self._fixture_for('Бородинський', days_ahead=1))
        self.assertFalse(draft.accounting_type)
        self.assertEqual(draft.state, 'needs_review')
        with self.assertRaises(UserError):
            draft.action_confirm()

    def test_regulated_accounting_blocked_for_client(self):
        self.counterparty.write({'hd_cc_company_for_regl_acc_type_blocked_ids': [Command.link(self.company.id)]})
        draft = self._manual_draft(days_ahead=1)
        with self.assertRaises(UserError):
            draft.action_confirm()
        self.assertFalse(self._orders_for(1))

    def test_company_comes_from_the_delivery_point(self):
        other_company = self.env['res.company'].create({'name': 'AI Test Company 2'})
        self.delivery_point.hd_dp_company_id = other_company
        draft = self._extract({'commitment_date_iso': None, 'product_lines': []})
        self.assertEqual(draft.company_id, other_company)

    def test_default_company_setting_when_delivery_point_has_none(self):
        other_company = self.env['res.company'].create({'name': 'AI Test Company 2'})
        self.env['asterisk_plus.settings'].set_param('ai_default_company_id', other_company)
        draft = self._extract({'commitment_date_iso': None, 'product_lines': []})
        self.assertEqual(draft.company_id, other_company)

    def _place_first_order(self, lines):
        """A real order for tomorrow, placed through a first draft.
        `lines` = [(product_text, qty), ...]
        """
        draft = self._extract({
            'commitment_date_iso': (date.today() + timedelta(days=1)).isoformat(),
            'product_lines': [
                {'mention': text, 'product_text': text, 'quantity': qty, 'unit': 'шт'} for text, qty in lines
            ],
        })
        return draft.action_confirm()

    @staticmethod
    def _order_line(order, product):
        return order.sale_order_wizard_lines.filtered(lambda l: l.product_template_id == product)

    def test_second_voicemail_shows_the_existing_order_instead_of_confirming(self):
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        order = self._place_first_order([('Бородинський', 2)])

        draft = self._extract(self._fixture_for('Бородинський', quantity=3, days_ahead=1))

        self.assertEqual(draft.existing_order_id, order)
        self.assertEqual(draft.line_ids.qty_in_existing_order, 2)
        with self.assertRaises(UserError):
            draft.action_confirm()

    def test_add_to_existing_order_sums_and_keeps_other_trades(self):
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        order = self._place_first_order([('Бородинський', 2)])
        line = self._order_line(order, borodinsky)
        order.update_line_amount(line, line.product_uom_qty, 4, 0)  # the 2nd delivery was ordered too

        draft = self._extract(self._fixture_for('Бородинський', quantity=3, days_ahead=1))
        self.assertEqual(draft.action_add_to_existing_order(), order)

        self.assertEqual(line.product_uom_qty, 5)
        self.assertEqual(line.product_uom_qty_2nd, 4)
        self.assertEqual(draft.state, 'order_created')
        self.assertEqual(draft.order_wizard_id, order)
        self.assertFalse(draft.existing_order_id)
        self.assertEqual(len(self._orders_for(1)), 1)

    def test_replace_quantities_only_touches_mentioned_products(self):
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        darnytsky = self.make_gln_candidate('Дарницький')
        order = self._place_first_order([('Бородинський', 2), ('Дарницький', 1)])

        draft = self._extract(self._fixture_for('Бородинський', quantity=3, days_ahead=1))
        draft.action_replace_in_existing_order()

        self.assertEqual(self._order_line(order, borodinsky).product_uom_qty, 3)
        self.assertEqual(self._order_line(order, darnytsky).product_uom_qty, 1)

    def test_add_to_an_existing_order_saved_without_products(self):
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        empty_order = self.make_confirmed_order(date.today() + timedelta(days=1), order_state='draft')

        draft = self._extract(self._fixture_for('Бородинський', quantity=3, days_ahead=1))
        self.assertEqual(draft.existing_order_id, empty_order)
        draft.action_add_to_existing_order()

        self.assertEqual(self._order_line(empty_order, borodinsky).product_uom_qty, 3)

    def test_cron_never_merges_into_an_existing_order(self):
        """Addition or repeat of the first call? Only a human can tell."""
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        order = self._place_first_order([('Бородинський', 2)])

        draft = self._extract(self._fixture_for('Бородинський', quantity=2, days_ahead=1))
        self.assertEqual(draft.state, 'matched', self._confidence_report(draft))
        self.env['hd.cc.ai.order.draft']._cron_confirm_matched_drafts()

        self.assertEqual(draft.state, 'needs_review')
        self.assertEqual(draft.existing_order_id, order)
        self.assertEqual(self._order_line(order, borodinsky).product_uom_qty, 2)

    def test_same_product_mentions_are_summed_on_the_order(self):
        """Also the end-to-end check that quantities really land on the
        generated order lines and the order ends up confirmed.
        """
        self.make_contract()
        borodinsky = self.make_gln_candidate('Бородинський')
        draft = self._extract({
            'commitment_date_iso': (date.today() + timedelta(days=1)).isoformat(),
            'product_lines': [
                {'mention': '2 Бородинський', 'product_text': 'Бородинський', 'quantity': 2, 'unit': 'шт'},
                {'mention': 'ще 3 Бородинського', 'product_text': 'Бородинського', 'quantity': 3, 'unit': 'шт'},
            ],
        })
        order = draft.action_confirm()
        order_line = order.sale_order_wizard_lines.filtered(lambda l: l.product_template_id == borodinsky)
        self.assertEqual(order_line.product_uom_qty, 5)
        self.assertEqual(order.order_state, 'confirmed')

    def test_unit_that_is_not_pieces_needs_review(self):
        self.make_contract()
        self.make_gln_candidate('Бородинський')
        draft = self._extract({
            'commitment_date_iso': (date.today() + timedelta(days=1)).isoformat(),
            'product_lines': [
                {'mention': '2 ящики Бородинського', 'product_text': 'Бородинський', 'quantity': 2, 'unit': 'ящики'},
            ],
        })
        self.assertTrue(draft.line_ids.unit_mismatch)
        self.assertTrue(draft.line_ids.needs_review)
        self.assertEqual(draft.state, 'needs_review')

    def test_past_commitment_date_is_kept_but_not_trusted(self):
        yesterday = date.today() - timedelta(days=1)
        draft = self._extract({'commitment_date_iso': yesterday.isoformat(), 'product_lines': []})
        self.assertEqual(draft.commitment_date, yesterday)
        self.assertEqual(draft.commitment_date_confidence, 0.0)
        self.assertEqual(draft.state, 'needs_review')

    def test_no_commitment_date_stays_needs_review(self):
        """No resolvable date → header confidence can't clear the threshold,
        and product/contract matching is never attempted without one.
        """
        draft = self._draft_with_fixture({
            'counterparty_name_heard': 'Test shop',
            'commitment_date_iso': None,
            'product_lines': [],
        })
        self.assertEqual(draft.state, 'needs_review')
        self.assertEqual(draft.partner_id, self.counterparty)
        self.assertEqual(draft.counterparty_confidence, 1.0)
        self.assertEqual(draft.commitment_date_confidence, 0.0)

    def test_unknown_calling_number_never_guesses_counterparty(self):
        other_call = self.env['asterisk_plus.call'].create({
            'calling_number': '+380669999999', 'called_number': '0800300000',
        })
        other_recording = self.env['asterisk_plus.recording'].create({
            'call': other_call.id, 'transcript': '<p>...</p>',
        })
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': other_recording.id})
        draft.with_context(ai_extractor_override=StubOrderExtractor(fixture={
            'counterparty_name_heard': 'Some name the LLM heard',
            'product_lines': [],
        })).action_extract()

        self.assertFalse(draft.partner_id)
        self.assertEqual(draft.counterparty_confidence, 0.0)
        self.assertEqual(draft.state, 'needs_review')

    def test_extraction_exception_routes_to_needs_review(self):
        class BrokenExtractor(StubOrderExtractor):
            def extract(self, transcript_text, context=None):
                raise RuntimeError('boom')

        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self.recording.id})
        draft.with_context(ai_extractor_override=BrokenExtractor()).action_extract()
        self.assertEqual(draft.state, 'needs_review')
        self.assertIn('boom', draft.llm_notes)

    def test_create_from_recording_is_idempotent(self):
        first = self.env['hd.cc.ai.order.draft'].create_from_recording(self.recording)
        second = self.env['hd.cc.ai.order.draft'].create_from_recording(self.recording)
        self.assertEqual(first, second)

    def test_reject_sets_state_and_reason(self):
        draft = self._draft_with_fixture({'commitment_date_iso': None, 'product_lines': []})
        draft.action_reject(reason='client called back, no longer needed')
        self.assertEqual(draft.state, 'rejected')
        self.assertEqual(draft.rejection_reason, 'client called back, no longer needed')

    def test_confirm_requires_header_fields(self):
        draft = self._draft_with_fixture({'commitment_date_iso': None, 'product_lines': []})
        with self.assertRaises(Exception):
            draft.action_confirm()

    def test_confirm_creates_order_and_generates_lines_explicitly(self):
        """The order record itself lands with the draft's header fields.
        Quantities on generated lines (the "server-side create() does not
        fire onchanges" subtlety) are covered with a real contract/GLN
        fixture in test_same_product_mentions_are_summed_on_the_order.
        """
        draft = self.env['hd.cc.ai.order.draft'].create({'recording_id': self.recording.id})
        draft.write({
            'partner_id': self.counterparty.id,
            'delivery_point_id': self.delivery_point.id,
            'commitment_date': date.today() + timedelta(days=1),
            'state': 'needs_review',
        })
        order = draft.action_confirm()
        self.assertEqual(draft.state, 'order_created')
        self.assertEqual(draft.order_wizard_id, order)
        self.assertEqual(order.partner_id, self.counterparty)
        self.assertEqual(order.partner_shipping_id, self.delivery_point)

    def test_cron_confirms_matched_drafts_only(self):
        matched = self.env['hd.cc.ai.order.draft'].create({'recording_id': self.recording.id})
        matched.write({
            'partner_id': self.counterparty.id,
            'delivery_point_id': self.delivery_point.id,
            'commitment_date': date.today() + timedelta(days=1),
            'state': 'matched',
        })
        other_recording = self.env['asterisk_plus.recording'].create({
            'call': self.call.id, 'transcript': '<p>...</p>',
        })
        untouched = self.env['hd.cc.ai.order.draft'].create({'recording_id': other_recording.id})
        untouched.with_context(ai_extractor_override=StubOrderExtractor(fixture={
            'commitment_date_iso': None, 'product_lines': [],
        })).action_extract()
        self.assertEqual(untouched.state, 'needs_review')

        self.env['hd.cc.ai.order.draft']._cron_confirm_matched_drafts()

        self.assertEqual(matched.state, 'order_created')
        self.assertTrue(matched.order_wizard_id)
        self.assertEqual(untouched.state, 'needs_review')

    def test_cron_failure_leaves_no_half_created_order(self):
        """A failure after create() (lines, quantities...) must roll the
        order back with it, not leave an empty order in the database.
        """
        draft = self._manual_draft(days_ahead=1, state='matched')
        Order = type(self.env['hd.cc.order.wizard'])
        with patch.object(Order, '_generate_order_lines', side_effect=RuntimeError('lines boom')):
            self.env['hd.cc.ai.order.draft']._cron_confirm_matched_drafts()

        self.assertEqual(draft.state, 'needs_review')
        self.assertIn('lines boom', draft.llm_notes)
        self.assertFalse(self._orders_for(1))

    def test_cron_user_without_timezone_routes_to_review(self):
        """The system user running crons has no timezone, and hd_cc's line
        generation can't work without one -- fail clearly, per draft.
        """
        no_tz_user = self.make_operator(login='ai_test_no_tz', tz=False)
        self.env['asterisk_plus.settings'].set_param('ai_order_user_id', no_tz_user)
        draft = self._manual_draft(days_ahead=1, state='matched')

        self.env['hd.cc.ai.order.draft']._cron_confirm_matched_drafts()

        self.assertEqual(draft.state, 'needs_review')
        self.assertIn('timezone', draft.llm_notes)
        self.assertFalse(self._orders_for(1))
