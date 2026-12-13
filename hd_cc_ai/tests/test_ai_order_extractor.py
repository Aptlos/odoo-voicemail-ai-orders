"""Plain unittest for tools/ai_order_extractor.py — no Odoo bootstrap and no
AWS: the Bedrock client is replaced by a fake that returns canned responses
shaped like the Anthropic SDK's. Loaded by file path for the same reason as
test_order_matching.py. Run as:
python3 hd_cc_ai/tests/test_ai_order_extractor.py
"""
import importlib.util
import os
import unittest
from types import SimpleNamespace

ex = None


def setUpModule():
    global ex
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        'ai_order_extractor', os.path.join(here, '..', 'tools', 'ai_order_extractor.py'))
    ex = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ex)


def _response(content, stop_reason='tool_use', stop_details=None):
    return SimpleNamespace(
        content=content, stop_reason=stop_reason, stop_details=stop_details,
        usage=SimpleNamespace(input_tokens=1200, output_tokens=300),
    )


def _tool_use(name, payload):
    return SimpleNamespace(type='tool_use', name=name, input=payload)


def _text(text):
    return SimpleNamespace(type='text', text=text)


class _FakeClient:
    def __init__(self, response):
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        self._response = response

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self._response


def _extractor(response, provider='bedrock'):
    if provider == 'anthropic':
        extractor = ex.AnthropicOrderExtractor(model_id='claude-opus-5-5')
    else:
        extractor = ex.BedrockOrderExtractor(region='eu-central-1', model_id='anthropic.claude-opus-5-5')
    client = _FakeClient(response)
    extractor._get_client = lambda: client
    return extractor, client


ORDER = {
    'counterparty_name_heard': None, 'delivery_point_hint': None,
    'commitment_date_text': 'завтра', 'commitment_date_iso': '2026-10-05',
    'product_lines': [{'mention': 'дві буханки сірого', 'product_text': 'сірий хліб',
                       'quantity': 2, 'unit': 'буханка'}],
    'notes': None,
}


class TestParseJsonObject(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(ex.parse_json_object('{"a": 1}'), {'a': 1})

    def test_fenced_object(self):
        self.assertEqual(ex.parse_json_object('```json\n{"a": 1}\n```'), {'a': 1})

    def test_object_inside_prose(self):
        self.assertEqual(ex.parse_json_object('Ось результат: {"a": 1}. Готово.'), {'a': 1})

    def test_no_object_is_an_error(self):
        with self.assertRaises(ex.ExtractionError):
            ex.parse_json_object('не можу відповісти')


class TestBedrockExtract(unittest.TestCase):
    def test_tool_call_is_the_result(self):
        extractor, client = _extractor(_response([_tool_use('record_order', ORDER)]))
        self.assertEqual(extractor.extract('…', context={'reference_date': '2026-10-04'}), ORDER)

        request = client.requests[0]
        self.assertEqual(request['model'], 'anthropic.claude-opus-5-5')
        self.assertEqual(request['tools'][0]['name'], 'record_order')
        self.assertEqual(request['tool_choice'], {'type': 'auto'})
        self.assertIn('2026-10-04', request['system'])

    def test_text_reply_falls_back_to_json_parsing(self):
        extractor, _client = _extractor(_response(
            [_text('```json\n{"product_lines": []}\n```')], stop_reason='end_turn'))
        self.assertEqual(extractor.extract('…'), {'product_lines': []})

    def test_refusal_is_an_error_not_an_empty_order(self):
        extractor, _client = _extractor(_response(
            [], stop_reason='refusal', stop_details=SimpleNamespace(category='cyber')))
        with self.assertRaises(ex.ExtractionError):
            extractor.extract('…')

    def test_cut_off_reply_is_an_error(self):
        extractor, _client = _extractor(_response([_text('{"product_li')], stop_reason='max_tokens'))
        with self.assertRaises(ex.ExtractionError):
            extractor.extract('…')

    def test_usage_is_recorded_per_call(self):
        extractor, _client = _extractor(_response([_tool_use('record_order', ORDER)]))
        extractor.extract('…')
        extractor.extract('…')
        self.assertEqual(extractor.usage, [{'input_tokens': 1200, 'output_tokens': 300}] * 2)


class TestProviders(unittest.TestCase):
    """Same prompts, tools and parsing; only the client and fallback differ."""

    def test_anthropic_api_asks_for_server_side_fallback(self):
        extractor, client = _extractor(_response([_tool_use('record_order', ORDER)]), provider='anthropic')
        self.assertEqual(extractor.extract('…'), ORDER)
        request = client.requests[0]
        self.assertEqual(request['model'], 'claude-opus-5-5')
        self.assertEqual(request['fallbacks'], 'default')
        self.assertEqual(request['betas'], ['server-side-fallback-2026-07-01'])

    def test_bedrock_sends_no_fallback_fields(self):
        """Bedrock rejects server-side fallbacks -- it gets the client-side
        middleware instead, so the request itself must not carry them.
        """
        extractor, client = _extractor(_response([_tool_use('record_order', ORDER)]))
        extractor.extract('…')
        self.assertNotIn('fallbacks', client.requests[0])
        self.assertNotIn('betas', client.requests[0])


class TestBedrockSelectProducts(unittest.TestCase):
    def test_choices_are_keyed_by_line(self):
        extractor, client = _extractor(_response([_tool_use('choose_products', {'choices': [
            {'line': 0, 'candidate_id': 12, 'certainty': 'high', 'reason': 'сірий — житньо-пшеничний'},
            {'line': '1', 'candidate_id': None, 'reason': 'не впевнений'},
        ]})]))
        choices = extractor.select_products(
            [{'line': 0, 'mention': 'сірого', 'product_text': 'сірий хліб'},
             {'line': 1, 'mention': 'щось', 'product_text': 'щось'}],
            [{'id': 12, 'name': 'Дарницький'}, {'id': 13, 'name': 'Бородинський'}],
            transcript_text='Дві буханки сірого на завтра',
        )
        self.assertEqual(choices[0], {'candidate_id': 12, 'certainty': 'high', 'reason': 'сірий — житньо-пшеничний'})
        self.assertIsNone(choices[1]['candidate_id'])
        self.assertEqual(choices[1]['certainty'], 'low')
        prompt = client.requests[0]['messages'][0]['content']
        self.assertIn('id 12: Дарницький', prompt)
        self.assertIn('Дві буханки сірого на завтра', prompt)


if __name__ == '__main__':
    unittest.main()
