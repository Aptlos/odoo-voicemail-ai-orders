"""Plain unittest for tools/order_matching.py — no Odoo bootstrap required."""
import importlib.util
import os
import unittest

om = None


def setUpModule():
    """Load tools/order_matching.py by file path, bypassing the hd_cc_ai
    package entirely (see module docstring for why a normal import can't
    be used here). unittest calls this once, before any test in the file.
    """
    global om
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        'order_matching', os.path.join(here, '..', 'tools', 'order_matching.py'))
    om = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(om)


class TestScoreProductMention(unittest.TestCase):
    def test_generic_word_without_history_stays_low_confidence(self):
        """"сірий" with only "Бородинський" as candidate, no purchase history:
        a pure linguistic hit must NOT be auto-trusted.
        """
        candidates = [om.Candidate(key=1, name='Бородинський')]
        result = om.score_product_mention('2 буханки сірого', candidates, corroborated_keys=set())
        self.assertEqual(result.best_candidate_key, 1)
        self.assertLess(result.product_match_confidence, 0.8)

    def test_generic_word_corroborated_by_recent_history_is_trusted(self):
        """Same phrase, but the client's last confirmed order also had this
        product — that's real evidence, not a guess.
        """
        candidates = [om.Candidate(key=1, name='Бородинський')]
        result = om.score_product_mention('2 буханки сірого', candidates, corroborated_keys={1})
        self.assertGreaterEqual(result.product_match_confidence, 0.8)

    def test_exact_name_without_history_is_still_high_confidence(self):
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Дарницький')]
        result = om.score_product_mention('Бородинський', candidates, corroborated_keys=set())
        self.assertEqual(result.best_candidate_key, 1)

    def test_case_does_not_matter(self):
        """Transcripts come in lower case, catalog names capitalised: a
        one-word name must still be an exact match (it scored 87.5 before).
        """
        self.assertEqual(om.fuzzy_score('паляниця', 'Паляниця'), 100)
        candidates = [om.Candidate(key=1, name='Паляниця'), om.Candidate(key=2, name='Батон нарізний')]
        result = om.score_product_mention('паляниця', candidates, corroborated_keys=set())
        self.assertEqual(result.best_candidate_key, 1)
        self.assertEqual(result.product_match_confidence, om.CONFIDENCE_HIGH_UNCORROBORATED)

    def test_near_tie_forces_low_confidence(self):
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Дарницький')]
        result = om.score_product_mention('темний хліб', candidates, corroborated_keys={1, 2})
        self.assertLessEqual(result.product_match_confidence, 0.35)

    def test_history_breaks_a_near_tie_when_it_backs_exactly_one_side(self):
        """Two candidates score too close to call by wording alone -- but if
        the client's history backs exactly one of them and not the other,
        that's precisely the situation history exists to resolve. Without
        this, corroboration would only ever reinforce an already-clear
        winner and could never actually break a tie, which defeats its
        purpose.
        """
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Дарницький')]
        result = om.score_product_mention('темний хліб', candidates, corroborated_keys={1})
        self.assertEqual(result.best_candidate_key, 1)
        self.assertGreaterEqual(result.product_match_confidence, 0.8)

    def test_near_tie_stays_ambiguous_when_both_sides_corroborated(self):
        """If the client's history has confirmed BOTH near-tied candidates
        before (they genuinely alternate), history can't pick a side --
        this must stay ambiguous, unlike the single-sided case above.
        """
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Дарницький')]
        result = om.score_product_mention('темний хліб', candidates, corroborated_keys={1, 2})
        self.assertLess(result.product_match_confidence, 0.8)

    def test_history_backing_every_plausible_candidate_is_no_evidence(self):
        """Real voicemail: "три Дарницьких" was transcribed as "трі
        днівських". It shares only an ending with Бородинський (67% vs 53%
        for Дарницький), and the client buys both -- so history can't say
        which one is meant, and a mediocre spelling match must not be
        lifted to 0.80 just because the product is in the last order.
        """
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Дарницький')]
        result = om.score_product_mention('днівський', candidates, corroborated_keys={1, 2})
        self.assertFalse(result.corroborated)
        self.assertLess(result.product_match_confidence, 0.8)

    def test_history_still_counts_when_the_rival_is_far_behind(self):
        candidates = [om.Candidate(key=1, name='Бородинський'), om.Candidate(key=2, name='Круасан')]
        result = om.score_product_mention('Бородинського', candidates, corroborated_keys={1, 2})
        self.assertTrue(result.corroborated)
        self.assertGreaterEqual(result.product_match_confidence, 0.8)

    def test_no_candidates_returns_low_confidence_no_match(self):
        result = om.score_product_mention('щось', [], corroborated_keys=set())
        self.assertIsNone(result.best_candidate_key)
        self.assertLess(result.product_match_confidence, 0.8)


class TestQuantityAnomaly(unittest.TestCase):
    def test_cold_start_client_is_neutral_not_penalized(self):
        self.assertEqual(om.quantity_anomaly_score(20, None), 0.0)
        self.assertEqual(om.quantity_anomaly_score(20, 0), 0.0)

    def test_matching_history_scores_zero(self):
        self.assertEqual(om.quantity_anomaly_score(2, 2), 0.0)

    def test_wild_deviation_scores_one(self):
        self.assertEqual(om.quantity_anomaly_score(20, 2, anomaly_ratio=0.75), 1.0)

    def test_moderate_deviation_scores_between(self):
        score = om.quantity_anomaly_score(3, 2, anomaly_ratio=0.75)
        self.assertGreater(score, 0.0)
        self.assertLess(score, 1.0)


class TestAliasConfidence(unittest.TestCase):
    def test_zero_confirmations_is_zero(self):
        self.assertEqual(om.alias_confidence(0), 0.0)

    def test_confidence_grows_with_repeated_confirmation(self):
        scores = [om.alias_confidence(n) for n in range(1, 4)]
        for a, b in zip(scores, scores[1:]):
            self.assertLess(a, b)

    def test_first_confirmation_alone_is_not_enough_to_auto_trust(self):
        self.assertLess(om.alias_confidence(1), 0.8)

    def test_repeated_confirmation_eventually_crosses_default_threshold(self):
        self.assertGreaterEqual(om.alias_confidence(4), 0.8)

    def test_confidence_is_capped_below_one(self):
        self.assertLess(om.alias_confidence(100), 1.0)


class TestAliasLevels(unittest.TestCase):
    def test_auto_confirmations_count_at_half_weight(self):
        self.assertEqual(om.effective_confirmations(1, 2), 2)
        self.assertLess(om.alias_confidence(om.effective_confirmations(0, 1)), om.alias_confidence(1))

    def test_borrowed_knowledge_alone_never_reaches_the_threshold(self):
        """What other delivery points / other clients confirmed is a hint,
        not proof: however often, it can't auto-confirm on its own.
        """
        for level in ('counterparty', 'company'):
            self.assertLess(om.alias_confidence(1000, level), 0.8, level)

    def test_closer_levels_are_stronger_evidence(self):
        for n in (1, 3, 10):
            self.assertGreater(om.alias_confidence(n, 'delivery_point'), om.alias_confidence(n, 'counterparty'))
            self.assertGreater(om.alias_confidence(n, 'counterparty'), om.alias_confidence(n, 'company'))

    def test_clear_majority_is_dominant(self):
        self.assertEqual(om.dominant_alias({'Бородинський': 4, 'Дарницький': 1}), ('Бородинський', 4))

    def test_split_opinions_are_no_answer(self):
        self.assertIsNone(om.dominant_alias({'Бородинський': 3, 'Дарницький': 2}))
        self.assertIsNone(om.dominant_alias({}))


class TestCombineVotes(unittest.TestCase):
    def test_no_votes(self):
        result = om.combine_votes([])
        self.assertIsNone(result.key)
        self.assertEqual(result.confidence, 0.0)

    def test_single_vote_passes_through(self):
        result = om.combine_votes([om.Vote('llm', 1, 0.6)])
        self.assertEqual((result.key, result.confidence, result.conflict), (1, 0.6, False))

    def test_agreeing_sources_are_stronger_than_either(self):
        """Cold start: the LLM reads "сірий" as Дарницький (0.60) and other
        clients of the company confirmed the same (0.60) -- together that's
        enough to trust, while each alone was not.
        """
        result = om.combine_votes([om.Vote('llm', 1, 0.6), om.Vote('alias:company', 1, 0.6)])
        self.assertAlmostEqual(result.confidence, 0.84)
        self.assertGreaterEqual(result.confidence, 0.8)

    def test_learning_never_lowers_an_agreeing_verdict(self):
        """Regression: a draft auto-confirmed at 0.80 on purchase history
        creates a 1x alias (0.55). The same phrase next time must not drop
        just because the alias now exists.
        """
        result = om.combine_votes([om.Vote('fuzzy', 1, 0.8), om.Vote('alias:delivery_point', 1, 0.55)])
        self.assertGreater(result.confidence, 0.8)

    def test_disagreement_goes_to_a_human(self):
        """History says one product, the LLM another: neither side can be
        auto-trusted, however strong it is alone.
        """
        result = om.combine_votes([om.Vote('fuzzy', 1, 0.95), om.Vote('llm', 2, 0.6)])
        self.assertEqual(result.key, 1)
        self.assertTrue(result.conflict)
        self.assertLess(result.confidence, 0.8)

    def test_unsure_vote_never_helps_its_own_candidate(self):
        """"Maybe Бородинський" agreeing with an exact-name hit is no reason
        to skip review: confidence stays what the sure source gave.
        """
        result = om.combine_votes([om.Vote('fuzzy', 1, 0.6), om.Vote('llm_unsure', 1, 0.35, supports=False)])
        self.assertEqual(result.key, 1)
        self.assertAlmostEqual(result.confidence, 0.6)

    def test_unsure_vote_still_disputes_another_candidate(self):
        """The real "днівський" case: spelling leans Бородинський, the LLM
        suspects a misheard Дарницький -- that doubt must show.
        """
        result = om.combine_votes([om.Vote('fuzzy', 1, 0.8), om.Vote('llm_unsure', 2, 0.35, supports=False)])
        self.assertEqual(result.key, 1)
        self.assertTrue(result.conflict)
        self.assertAlmostEqual(result.confidence, 0.8 * 0.65)

    def test_only_unsure_votes_pick_no_winner(self):
        result = om.combine_votes([om.Vote('llm_unsure', 2, 0.35, supports=False)])
        self.assertIsNone(result.key)
        self.assertEqual(result.weight, {2: 0.35})

    def test_confidence_is_capped_below_one(self):
        votes = [om.Vote('fuzzy', 1, 0.95), om.Vote('llm', 1, 0.6), om.Vote('alias:delivery_point', 1, 0.97)]
        self.assertLess(om.combine_votes(votes).confidence, 1.0)


class TestLocalPrecedence(unittest.TestCase):
    def test_llm_yields_to_what_this_delivery_point_confirmed(self):
        """This client calls Бородинський "сірий"; the LLM's general reading
        (Дарницький) must stop disputing that once people confirmed it here.
        """
        votes = [om.Vote('fuzzy', 'Б', 0.8), om.Vote('llm', 'Д', 0.6), om.Vote('alias:delivery_point', 'Б', 0.55)]
        kept, overridden = om.apply_local_precedence(votes)
        self.assertEqual([v.source for v in overridden], ['llm'])
        self.assertGreaterEqual(om.combine_votes(kept).confidence, 0.8)

    def test_llm_stays_a_voice_without_local_confirmations(self):
        """Other clients' habits don't override the LLM -- only this delivery point's."""
        votes = [om.Vote('llm', 'Д', 0.6), om.Vote('alias:company', 'Б', 0.5)]
        kept, overridden = om.apply_local_precedence(votes)
        self.assertEqual((kept, overridden), (votes, []))

    def test_agreeing_llm_is_kept(self):
        votes = [om.Vote('llm', 'Б', 0.6), om.Vote('alias:delivery_point', 'Б', 0.55)]
        self.assertEqual(om.apply_local_precedence(votes), (votes, []))


class TestPhraseKey(unittest.TestCase):
    def test_inflected_forms_of_the_same_phrase_share_a_key(self):
        self.assertEqual(om.phrase_key('сірий хліб'), om.phrase_key('Сірого хліба'))
        self.assertEqual(om.phrase_key('бородинський'), om.phrase_key('бородинського'))

    def test_soft_stem_adjectives_share_a_key(self):
        self.assertEqual(om.phrase_key('кирпичик житній'), om.phrase_key('кирпичика житнього'))
        self.assertEqual(om.phrase_key('житній'), om.phrase_key('житньої'))

    def test_generic_words_dont_split_a_phrase(self):
        """Real voicemail: "сірий хліб" one time, just "сірий" the next."""
        self.assertEqual(om.phrase_key('сірий хліб'), om.phrase_key('сірий'))
        self.assertEqual(om.phrase_key('буханка сірого хліба'), om.phrase_key('сірий'))

    def test_a_phrase_of_only_generic_words_keeps_its_key(self):
        self.assertEqual(om.phrase_key('хліб'), 'хліб')

    def test_product_name_words_are_kept(self):
        self.assertNotEqual(om.phrase_key('батон нарізний'), om.phrase_key('нарізний'))

    def test_different_words_stay_apart(self):
        self.assertNotEqual(om.phrase_key('білий хліб'), om.phrase_key('сірий хліб'))

    def test_empty(self):
        self.assertEqual(om.phrase_key(None), '')
        self.assertEqual(om.phrase_key('  '), '')


class TestUnits(unittest.TestCase):
    def test_no_unit_or_piece_units_are_countable(self):
        for unit in (None, '', 'шт', 'штуки', 'буханки', 'батонів'):
            self.assertTrue(om.unit_is_countable(unit), unit)

    def test_the_lines_own_base_unit_is_countable(self):
        self.assertTrue(om.unit_is_countable('упаковки', base_unit_name='упаковка'))

    def test_packaging_or_weight_units_are_not(self):
        for unit in ('ящик', 'ящики', 'лоток', 'кг'):
            self.assertFalse(om.unit_is_countable(unit, base_unit_name='шт.'), unit)


class TestSpeechRecognitionConfidence(unittest.TestCase):
    WORDS = [['буханки', 0.97], ['сірого', 0.93], ['І', 0.88], ['трі', 0.71], ['днівських', 0.41],
             ['Дякую', 0.99]]

    def test_unsure_words_are_marked_for_the_llm(self):
        text = '*Speaker 1:* буханки сірого. І трі днівських. Дякую.'
        self.assertEqual(om.annotate_transcript(text, self.WORDS, threshold=0.6),
                         '*Speaker 1:* буханки сірого. І трі днівських[?]. Дякую.')

    def test_a_repeated_word_is_marked_only_where_it_was_unsure(self):
        words = [['сірий', 0.95], ['і', 0.9], ['сірий', 0.3]]
        self.assertEqual(om.annotate_transcript('сірий і сірий', words), 'сірий і сірий[?]')

    def test_no_word_confidences_leaves_the_text_alone(self):
        self.assertEqual(om.annotate_transcript('дві буханки', []), 'дві буханки')

    def test_marks_are_stripped_from_what_the_llm_copies(self):
        self.assertEqual(om.strip_asr_marks('трі днівських[?]'), 'трі днівських')

    def test_mention_confidence_is_its_weakest_word(self):
        self.assertEqual(om.mention_asr_confidence('трі днівських', self.WORDS), 0.41)
        self.assertEqual(om.mention_asr_confidence('буханки сірого', self.WORDS), 0.93)

    def test_paraphrased_mention_is_unknown_not_low(self):
        self.assertIsNone(om.mention_asr_confidence('три Дарницьких', self.WORDS))

    def test_unsure_recognition_caps_the_line(self):
        self.assertLessEqual(om.line_confidence(0.95, 0.0, asr_confidence=0.41), om.CONFIDENCE_LOW)
        self.assertAlmostEqual(om.line_confidence(0.95, 0.0, asr_confidence=0.93), 0.95)
        self.assertAlmostEqual(om.line_confidence(0.95, 0.0, asr_confidence=None), 0.95)


class TestLineConfidence(unittest.TestCase):
    def test_anomaly_lowers_but_never_zeroes_confidence(self):
        self.assertAlmostEqual(om.line_confidence(0.95, 0.0), 0.95)
        self.assertAlmostEqual(om.line_confidence(0.95, 1.0), 0.475)

    def test_unit_mismatch_caps_confidence_below_threshold(self):
        self.assertLessEqual(om.line_confidence(0.95, 0.0, unit_mismatch=True), om.CONFIDENCE_LOW)


if __name__ == '__main__':
    unittest.main()
