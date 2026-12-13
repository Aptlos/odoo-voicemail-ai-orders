"""Pure scoring functions for AI order-draft matching."""
import re
from dataclasses import dataclass
from typing import Optional

from rapidfuzz import fuzz, utils

CONFIDENCE_HIGH_CORROBORATED = 0.95
CONFIDENCE_HIGH_UNCORROBORATED = 0.60
CONFIDENCE_MEDIUM_CORROBORATED = 0.80
CONFIDENCE_LOW = 0.35

NEAR_TIE_MARGIN = 5.0

HISTORY_DISCRIMINATION_MARGIN = 30.0


def fuzzy_score(mention_text: str, name: str) -> float:
    """Spelling similarity 0..100, ignoring case and punctuation."""
    return fuzz.WRatio(mention_text, name, processor=utils.default_process)


@dataclass
class Candidate:
    key: object  # opaque identifier the caller uses to resolve back to a record
    name: str


@dataclass
class ProductMatchResult:
    best_candidate_key: Optional[object]
    best_score: float
    second_best_score: float
    corroborated: bool
    product_match_confidence: float


def score_product_mention(
    mention_text: str,
    candidates: list,
    corroborated_keys: set,
    high_score_threshold: float = 92.0,
) -> ProductMatchResult:
    """Fuzzy-match a spoken product mention against a narrowed candidate list."""
    if not candidates:
        return ProductMatchResult(None, 0.0, 0.0, False, CONFIDENCE_LOW)

    scored = sorted(
        ((c, fuzzy_score(mention_text, c.name)) for c in candidates),
        key=lambda pair: pair[1],
        reverse=True,
    )
    best_candidate, best_score = scored[0]
    second_best_score = scored[1][1] if len(scored) > 1 else 0.0
    score_by_key = {c.key: s for c, s in scored}

    def history_discriminates(key):
        if key not in corroborated_keys:
            return False
        return not any(
            other.key != key and other.key in corroborated_keys
            and score_by_key[key] - s < HISTORY_DISCRIMINATION_MARGIN
            for other, s in scored
        )

    contenders = [c for c, s in scored if best_score - s < NEAR_TIE_MARGIN]
    corroborated_contenders = [c for c in contenders if c.key in corroborated_keys]

    if len(contenders) == 1:
        winner = contenders[0]
        corroborated = history_discriminates(winner.key)
        if best_score >= high_score_threshold and corroborated:
            confidence = CONFIDENCE_HIGH_CORROBORATED
        elif best_score >= high_score_threshold and not corroborated:
            confidence = CONFIDENCE_HIGH_UNCORROBORATED
        elif corroborated:
            confidence = CONFIDENCE_MEDIUM_CORROBORATED
        else:
            confidence = CONFIDENCE_LOW
    elif len(corroborated_contenders) == 1 and history_discriminates(corroborated_contenders[0].key):
        winner = corroborated_contenders[0]
        confidence = CONFIDENCE_MEDIUM_CORROBORATED
    else:
        winner = best_candidate
        confidence = CONFIDENCE_LOW

    return ProductMatchResult(
        best_candidate_key=winner.key,
        best_score=best_score,
        second_best_score=second_best_score,
        corroborated=history_discriminates(winner.key),
        product_match_confidence=confidence,
    )


def quantity_anomaly_score(
    qty_heard: float,
    qty_history_reference: Optional[float],
    anomaly_ratio: float = 0.75,
) -> float:
    """0 = matches history (or no history to compare against), 1 = wildly off."""
    if not qty_history_reference:
        return 0.0
    deviation = abs(qty_heard - qty_history_reference) / max(qty_history_reference, 1e-6)
    if deviation > anomaly_ratio:
        return 1.0
    return max(0.0, min(1.0, deviation / anomaly_ratio))


def line_confidence(product_match_confidence: float, qty_anomaly: float, unit_mismatch: bool = False,
                    asr_confidence: Optional[float] = None, asr_threshold: float = 0.6) -> float:
    """Anomaly only ever lowers confidence — it never rewrites the quantity."""
    confidence = product_match_confidence * (1 - 0.5 * qty_anomaly)
    if unit_mismatch:
        confidence = min(confidence, CONFIDENCE_LOW)
    if asr_confidence is not None and asr_confidence < asr_threshold:
        confidence = min(confidence, CONFIDENCE_LOW)
    return confidence


_UA_ENDINGS = sorted([
    'ього', 'ьому', 'ьої', 'ьою',
    'ого', 'ому', 'ими', 'іми', 'ами', 'ями',
    'ий', 'ій', 'ої', 'ою', 'ею', 'им', 'ім', 'их', 'іх', 'ах', 'ях', 'ам', 'ям', 'ів', 'ов', 'ев',
    'а', 'я', 'и', 'і', 'ї', 'у', 'ю', 'е', 'є', 'о', 'й', 'ь',
], key=len, reverse=True)
_MIN_STEM_LEN = 3
_WORD_RE = re.compile(r"[\w']+")


def _stem(word: str) -> str:
    for ending in _UA_ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= _MIN_STEM_LEN:
            return word[:-len(ending)]
    return word


_GENERIC_STEMS = {_stem(word) for word in (
    'хліб', 'хліба', 'хлібом', 'хлібина', 'хлібини', 'хлібин',
    'буханка', 'буханки', 'буханок', 'буханку',
    'шт', 'штука', 'штуки', 'штук', 'одиниця', 'одиниці', 'одиниць',
)}


def phrase_key(text: Optional[str]) -> str:
    """Inflection-insensitive key for a product phrase: "Сірого хліба" -> "сір"."""
    text = (text or '').lower().replace('’', "'").replace('ʼ', "'")
    stems = [_stem(word) for word in _WORD_RE.findall(text)]
    specific = [stem for stem in stems if stem not in _GENERIC_STEMS]
    return ' '.join(specific or stems)


_PIECE_UNIT_KEYS = {phrase_key(word) for word in (
    'шт', 'штука', 'штуки', 'штук', 'одиниця', 'одиниці', 'одиниць',
    'буханка', 'буханки', 'буханок', 'батон', 'батони', 'батонів',
    'хлібина', 'хлібини', 'хлібин', 'пачка', 'пачки', 'пачок',
)}


def unit_is_countable(unit_heard: Optional[str], base_unit_name: Optional[str] = None) -> bool:
    """True when the quantity heard can go onto the order line unconverted:
    no unit mentioned, a piece-like unit, or the line's own base unit name.
    Anything else (ящик, лоток, кг...) needs a human to convert it.
    """
    key = phrase_key(unit_heard)
    if not key:
        return True
    return key in _PIECE_UNIT_KEYS or (bool(base_unit_name) and key == phrase_key(base_unit_name))


ALIAS_CONFIDENCE_BASE = 0.55
ALIAS_CONFIDENCE_STEP = 0.15
ALIAS_CONFIDENCE_CAP = 0.97

ALIAS_LEVELS = {
    'delivery_point': (ALIAS_CONFIDENCE_BASE, ALIAS_CONFIDENCE_STEP, ALIAS_CONFIDENCE_CAP),
    'counterparty':   (0.45, 0.10, 0.75),
    'company':        (0.40, 0.05, 0.65),
}
ALIAS_DOMINANCE_SHARE = 0.8


AUTO_CONFIRMATION_WEIGHT = 0.5


def effective_confirmations(operator_count: float, auto_count: float) -> float:
    return operator_count + AUTO_CONFIRMATION_WEIGHT * auto_count


def alias_confidence(confirmed_count: float, level: str = 'delivery_point') -> float:
    """confirmed_count is effective_confirmations(), so it can be fractional."""
    if confirmed_count <= 0:
        return 0.0
    base, step, cap = ALIAS_LEVELS[level]
    return min(cap, base + step * (confirmed_count - 1))


def dominant_alias(counts_by_key: dict, min_share: float = ALIAS_DOMINANCE_SHARE):
    """(key, count) of the product this phrase clearly means at one level,
    or None when confirmations are split -- e.g. {Бородинський: 4, Дарницький: 1}
    is a clear 80% answer, {Бородинський: 3, Дарницький: 2} is not.
    """
    total = sum(counts_by_key.values())
    if not total:
        return None
    key, count = max(counts_by_key.items(), key=lambda item: item[1])
    return (key, count) if count / total >= min_share else None


@dataclass
class Vote:
    """One source's opinion on which candidate a phrase means."""
    source: str        # 'fuzzy', 'llm', 'llm_unsure', 'alias:delivery_point', 'alias:counterparty', 'alias:company'
    key: object        # candidate key
    confidence: float
    detail: str = ''   # human-readable, for the evidence summary
    supports: bool = True


@dataclass
class CombinedResult:
    key: Optional[object]
    confidence: float
    support: dict      # key -> noisy-OR of the supporting votes for it
    conflict: bool     # another candidate also has votes
    weight: dict = None  # key -> noisy-OR of all votes for it, hedged ones included


COMBINED_CONFIDENCE_CAP = 0.97

LLM_UNSURE_CONFIDENCE = 0.35


def _noisy_or(current: float, confidence: float) -> float:
    return 1.0 - (1.0 - current) * (1.0 - confidence)


def apply_local_precedence(votes: list):
    """The LLM is prior knowledge -- what "сірий" usually means -- for when
    nothing is known about this client yet. Once people at this very
    delivery point have confirmed their own answer, a general-knowledge
    vote against it is no longer evidence: this client calls Бородинський
    "сірий", however unusual. Without this the LLM would dispute the same
    confirmed pairing forever and the delivery point could never be
    auto-confirmed.
    """
    local_keys = {v.key for v in votes if v.source == 'alias:delivery_point'}
    if not local_keys:
        return votes, []
    overridden = [v for v in votes if v.source in ('llm', 'llm_unsure') and v.key not in local_keys]
    return [v for v in votes if v not in overridden], overridden


def combine_votes(votes: list) -> CombinedResult:
    """Merge independent sources into one verdict per line."""
    support, weight = {}, {}
    for vote in votes:
        weight[vote.key] = _noisy_or(weight.get(vote.key, 0.0), vote.confidence)
        if vote.supports:
            support[vote.key] = _noisy_or(support.get(vote.key, 0.0), vote.confidence)
    if not support:
        return CombinedResult(None, 0.0, {}, False, weight)
    winner_key, winner = max(support.items(), key=lambda item: item[1])
    runner_up = max((w for key, w in weight.items() if key != winner_key), default=0.0)
    confidence = min(COMBINED_CONFIDENCE_CAP, winner * (1.0 - runner_up))
    return CombinedResult(winner_key, confidence, support, len(weight) > 1, weight)


ASR_UNSURE_MARK = '[?]'
ASR_MIN_WORD_CONFIDENCE = 0.6


def _asr_token(word: str) -> str:
    return re.sub(r"[^\w']", '', (word or '').lower().replace('’', "'"))


def annotate_transcript(text: str, words: list, threshold: float = ASR_MIN_WORD_CONFIDENCE) -> str:
    """Mark the words recognized below `threshold` in a transcript text."""
    if not words:
        return text
    out, cursor = [], 0
    for token in re.split(r'(\s+)', text):
        clean = _asr_token(token)
        if clean:
            for offset in range(cursor, min(cursor + 3, len(words))):
                if _asr_token(words[offset][0]) == clean:
                    if words[offset][1] < threshold:
                        word, trailing = re.match(r"^(.*?)([^\w']*)$", token).groups()
                        token = word + ASR_UNSURE_MARK + trailing
                    cursor = offset + 1
                    break
        out.append(token)
    return ''.join(out)


def strip_asr_marks(text: Optional[str]) -> Optional[str]:
    return text.replace(ASR_UNSURE_MARK, '').strip() if text else text


def mention_asr_confidence(mention: str, words: list) -> Optional[float]:
    """Lowest recognition confidence among the transcript words of a
    mention ("трі днівських" -> min of the two), or None when the mention
    can't be found in the transcript (the LLM paraphrased it).
    """
    tokens = [_asr_token(word) for word in (mention or '').split()]
    tokens = [token for token in tokens if token]
    if not tokens or not words:
        return None
    seq = [_asr_token(word) for word, _confidence in words]
    for start in range(len(seq) - len(tokens) + 1):
        if seq[start:start + len(tokens)] == tokens:
            return min(confidence for _word, confidence in words[start:start + len(tokens)])
    return None
