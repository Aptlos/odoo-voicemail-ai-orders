"""LLM-backed structured extraction of order intent from a call transcript."""
import json
import logging
import re

logger = logging.getLogger(__name__)

EXTRACTION_SYSTEM_PROMPT = """\
Ти аналізуєш транскрипт голосового повідомлення клієнта call-центру \
хлібозаводу, який телефонував, коли жоден оператор не відповів. Транскрипт \
отримано автоматичним розпізнаванням мовлення, тож у ньому можуть бути \
помилки, суржик і російські слова.

Сьогоднішня дата (дата дзвінка): {reference_date}. Використовуй її, щоб \
перевести відносні фрази на кшталт "завтра" чи "у четвер" в абсолютну дату.

Слова, які розпізнавач почув невпевнено, позначені [?] — вони могли бути \
сказані інакше. Познач таку неоднозначність у notes; у mention і product_text \
пиши слова без позначки [?].

Витягни намір замовлення і запиши його, викликавши інструмент record_order \
рівно один раз. Не вигадуй значень, яких немає в транскрипті: якщо щось не \
згадано — став null або порожній список. Кількість записуй числом, як її \
сказав клієнт ("дві" → 2), і не перераховуй одиниці.
"""

PRODUCT_CHOICE_SYSTEM_PROMPT = """\
Ти допомагаєш оператору хлібозаводу зрозуміти, які саме товари замовив клієнт \
у голосовому повідомленні. Клієнти часто називають хліб розмовно: "сірий", \
"чорний", "білий", "кирпичик", "батон", "нарізний" — а в асортименті товари \
мають офіційні назви.

Тобі дано асортимент, доступний саме цій точці доставки (id і назва), і \
згадки товарів з повідомлення. Для кожної згадки обери id товару з асортименту, \
який клієнт найімовірніше мав на увазі. Обирай ЛИШЕ з наданих id.

Транскрипт отримано автоматичним розпізнаванням мовлення, тож назва може бути \
почута з помилкою ("днівських" замість "Дарницьких"). Слова, які розпізнавач \
почув невпевнено, позначені [?]. Для кожної згадки вкажи certainty:
- "high" — ти впевнений, який це товар;
- "low" — це лише здогадка (наприклад, схоже на спотворену назву).
Якщо жоден товар не підходить навіть як здогадка — став candidate_id null.

Запиши вибір, викликавши інструмент choose_products рівно один раз.
"""

_NULLABLE_STRING = {'type': ['string', 'null']}

RECORD_ORDER_TOOL = {
    'name': 'record_order',
    'description': 'Записати намір замовлення, витягнутий з голосового повідомлення клієнта.',
    'input_schema': {
        'type': 'object',
        'properties': {
            'counterparty_name_heard': {**_NULLABLE_STRING, 'description': 'Назва клієнта, як почута.'},
            'delivery_point_hint': {**_NULLABLE_STRING, 'description': 'Згадка точки доставки чи адреси.'},
            'commitment_date_text': {**_NULLABLE_STRING, 'description': 'Фраза про дату доставки, напр. "завтра".'},
            'commitment_date_iso': {**_NULLABLE_STRING, 'description': 'Дата доставки у форматі YYYY-MM-DD.'},
            'product_lines': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'mention': {'type': 'string', 'description': 'Точна почута фраза про товар.'},
                        'product_text': {'type': 'string', 'description': 'Назва товару без кількості.'},
                        'quantity': {'type': 'number'},
                        'unit': {**_NULLABLE_STRING, 'description': 'Одиниця, напр. "буханка", "ящик".'},
                    },
                    'required': ['mention', 'product_text', 'quantity', 'unit'],
                    'additionalProperties': False,
                },
            },
            'notes': {**_NULLABLE_STRING, 'description': 'Коротко про неоднозначності.'},
        },
        'required': ['counterparty_name_heard', 'delivery_point_hint', 'commitment_date_text',
                     'commitment_date_iso', 'product_lines', 'notes'],
        'additionalProperties': False,
    },
}

CHOOSE_PRODUCTS_TOOL = {
    'name': 'choose_products',
    'description': 'Записати, який товар з асортименту означає кожна згадка.',
    'input_schema': {
        'type': 'object',
        'properties': {
            'choices': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'line': {'type': 'integer', 'description': 'Номер згадки.'},
                        'candidate_id': {'type': ['integer', 'null'], 'description': 'id з асортименту або null.'},
                        'certainty': {'type': 'string', 'enum': ['high', 'low'],
                                      'description': 'high — впевнений вибір, low — здогадка.'},
                        'reason': {'type': 'string', 'description': 'Коротко, чому.'},
                    },
                    'required': ['line', 'candidate_id', 'certainty', 'reason'],
                    'additionalProperties': False,
                },
            },
        },
        'required': ['choices'],
        'additionalProperties': False,
    },
}


class ExtractionError(Exception):
    """The model gave no usable answer (refusal, no tool call, unparsable text)."""


def parse_json_object(text: str) -> dict:
    """The first JSON object in a model's text reply."""
    text = (text or '').strip()
    fenced = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find('{')
    if start < 0:
        raise ExtractionError('No JSON object in model reply: %r' % text[:200])
    try:
        obj, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError as e:
        raise ExtractionError('Unparsable JSON in model reply: %s' % e) from e
    if not isinstance(obj, dict):
        raise ExtractionError('Model reply JSON is not an object.')
    return obj


class AIOrderExtractor:
    """Abstract extractor interface."""

    def __init__(self):
        self.usage = []

    def extract(self, transcript_text: str, context: dict | None = None) -> dict:
        raise NotImplementedError

    def select_products(self, lines: list, candidates: list, transcript_text: str = '') -> dict:
        """Closed-set product choice: for each line pick one of `candidates`."""
        return {}


class StubOrderExtractor(AIOrderExtractor):
    """Test/dev extractor — returns a fixed fixture, never calls a network."""

    def __init__(self, fixture: dict | None = None):
        super().__init__()
        self.fixture = fixture or {}

    def extract(self, transcript_text: str, context: dict | None = None) -> dict:
        return dict(self.fixture)

    def select_products(self, lines: list, candidates: list, transcript_text: str = '') -> dict:
        choices = self.fixture.get('product_choices') or {}
        id_by_name = {c['name']: c['id'] for c in candidates}
        result = {}
        for line in lines:
            key = line['product_text'] if line['product_text'] in choices else line['mention']
            if key not in choices:
                continue
            choice = choices[key]
            if isinstance(choice, dict):
                name, certainty = choice.get('name'), choice.get('certainty', 'high')
            else:
                name, certainty = choice, 'high'
            result[line['line']] = {
                'candidate_id': id_by_name.get(name, name) if name else None,
                'certainty': certainty,
                'reason': 'stub' if name else 'stub: no choice',
            }
        return result


class ClaudeOrderExtractor(AIOrderExtractor):
    """Claude through the official Anthropic SDK -- what both providers share."""

    MAX_TOKENS = 16000

    def __init__(self, model_id: str, effort: str = 'low'):
        super().__init__()
        self.model_id = model_id
        self.effort = effort

    def _get_client(self):
        raise NotImplementedError

    def _extra_request_args(self) -> dict:
        return {}

    def _call_tool(self, system_prompt: str, user_text: str, tool: dict) -> dict:
        response = self._get_client().beta.messages.create(
            model=self.model_id,
            max_tokens=self.MAX_TOKENS,
            system=system_prompt,
            messages=[{'role': 'user', 'content': user_text}],
            tools=[tool],
            tool_choice={'type': 'auto'},
            output_config={'effort': self.effort},
            **self._extra_request_args(),
        )
        self.usage.append({
            'input_tokens': response.usage.input_tokens or 0,
            'output_tokens': response.usage.output_tokens or 0,
        })
        if response.stop_reason == 'refusal':
            details = getattr(response, 'stop_details', None)
            raise ExtractionError('Model declined the request (%s).' % (
                getattr(details, 'category', None) or 'no category'))
        if response.stop_reason == 'max_tokens':
            raise ExtractionError('Model reply was cut off at max_tokens.')
        for block in response.content:
            if block.type == 'tool_use' and block.name == tool['name']:
                return dict(block.input)
        text = ''.join(block.text for block in response.content if block.type == 'text')
        logger.warning('Bedrock answered without calling %s; parsing the text reply.', tool['name'])
        return parse_json_object(text)

    def extract(self, transcript_text: str, context: dict | None = None) -> dict:
        context = context or {}
        system_prompt = EXTRACTION_SYSTEM_PROMPT.format(reference_date=context.get('reference_date', ''))
        return self._call_tool(system_prompt, transcript_text, RECORD_ORDER_TOOL)

    def select_products(self, lines: list, candidates: list, transcript_text: str = '') -> dict:
        user_text = '\n'.join([
            'Асортимент точки доставки:',
            *('- id %s: %s' % (c['id'], c['name']) for c in candidates),
            '',
            'Згадки товарів:',
            *('%s. "%s" (дослівно: "%s")' % (l['line'], l['product_text'], l['mention']) for l in lines),
            '',
            'Транскрипт для контексту:',
            transcript_text,
        ])
        result = self._call_tool(PRODUCT_CHOICE_SYSTEM_PROMPT, user_text, CHOOSE_PRODUCTS_TOOL)
        choices = {}
        for choice in result.get('choices') or []:
            if not isinstance(choice, dict):
                continue
            try:
                line = int(choice.get('line'))
            except (TypeError, ValueError):
                continue
            choices[line] = {
                'candidate_id': choice.get('candidate_id'),
                'certainty': 'high' if choice.get('certainty') == 'high' else 'low',
                'reason': choice.get('reason') or '',
            }
        return choices


class BedrockOrderExtractor(ClaudeOrderExtractor):
    """Claude in Amazon Bedrock (Messages-API endpoint, AnthropicBedrockMantle)."""

    def __init__(self, region: str, model_id: str, access_key: str | None = None,
                 secret_key: str | None = None, fallback_model_id: str | None = None,
                 effort: str = 'low'):
        super().__init__(model_id, effort=effort)
        self.region = region
        self.access_key = access_key or None
        self.secret_key = secret_key or None
        self.fallback_model_id = fallback_model_id or None

    def _get_client(self):
        from anthropic import AnthropicBedrockMantle, BetaRefusalFallbackMiddleware
        middleware = []
        if self.fallback_model_id:
            middleware.append(BetaRefusalFallbackMiddleware([{'model': self.fallback_model_id}]))
        return AnthropicBedrockMantle(
            aws_region=self.region,
            aws_access_key=self.access_key,
            aws_secret_key=self.secret_key,
            middleware=middleware or None,
        )


class AnthropicOrderExtractor(ClaudeOrderExtractor):
    """Claude through Anthropic's own API (console.anthropic.com)."""

    FALLBACK_BETA = 'server-side-fallback-2026-07-01'

    def __init__(self, model_id: str, api_key: str | None = None, effort: str = 'low'):
        super().__init__(model_id, effort=effort)
        self.api_key = api_key or None

    def _get_client(self):
        from anthropic import Anthropic
        return Anthropic(api_key=self.api_key)

    def _extra_request_args(self) -> dict:
        return {'betas': [self.FALLBACK_BETA], 'fallbacks': 'default'}
