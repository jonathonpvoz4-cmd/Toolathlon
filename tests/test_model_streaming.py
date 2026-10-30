"""Offline SSE checks using the benchmark's pinned OpenAI/Agents packages."""
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if not (ROOT / 'configs/global_configs.py').exists():
    config = ModuleType('configs.global_configs')
    config.global_configs = SimpleNamespace()
    sys.modules.setdefault('configs.global_configs', config)

import httpx
from agents import ModelSettings
from openai import AsyncOpenAI
from utils.api_model.model_provider import (
    OpenAIChatCompletionsModelWithRetry, TruncatedStreamError,
    ConverterWithExplicitReasoningContent, _dump_model,
)


class ModelStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, deltas, finish='stop', usage=False):
        def chunk(delta, reason=None):
            return {'id': 'test', 'object': 'chat.completion.chunk', 'created': 1,
                    'model': 'test', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
        records = [chunk({'role': 'assistant'})] + [chunk(delta) for delta in deltas]
        if finish is not None:
            records.append(chunk({}, finish))
        if usage:
            records.append({'id': 'test', 'object': 'chat.completion.chunk', 'created': 1,
                            'model': 'test', 'choices': [],
                            'usage': {'prompt_tokens': 10, 'completion_tokens': 20, 'total_tokens': 30}})
        wire = ''.join('data: ' + json.dumps(x, ensure_ascii=False) + '\n\n' for x in records)
        wire += 'data: [DONE]\n\n'
        requests = []
        async def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, content=wire.encode(), headers={'content-type': 'text/event-stream'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            model = OpenAIChatCompletionsModelWithRetry(
                'test', AsyncOpenAI(api_key='test', base_url='https://mock.invalid/v1', http_client=http),
                debug=False, short_model_name='test',
            )
            # This is the same override supplied by agent.generation in a platform run.
            model.extra_request_params = {'stream': True}
            settings = ModelSettings(include_usage=True)
            response = await model._fetch_response(None, 'hello', settings, [], None, [], None,
                                                   SimpleNamespace(include_data=lambda: False), stream=False)
            result = await model._collect_streamed_response(*response)
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0]['stream'])
        self.assertTrue(requests[0]['stream_options']['include_usage'])
        return result

    async def test_reasoning_aliases_and_unicode_are_preserved_without_duplicates(self):
        for field in ['reasoning', 'reasoning_content']:
            with self.subTest(field=field):
                response = await self.collect([{field: '推理'}, {field: '继续'}, {'content': '答'}, {'content': '案'}])
                parts = response.output[0].content
                self.assertEqual(parts[0].text, '答案')
                self.assertEqual(parts[-1].pure_thinking_str, '推理继续')
                messages = ConverterWithExplicitReasoningContent.items_to_messages([_dump_model(x) for x in response.output])
                self.assertEqual(messages[0]['reasoning_content'], '推理继续')
        response = await self.collect([{'reasoning': 'duplicate', 'reasoning_content': 'preferred'}, {'content': 'ok'}])
        self.assertEqual(response.output[0].content[-1].pure_thinking_str, 'preferred')

    async def test_parallel_tool_arguments_are_joined_by_index(self):
        response = await self.collect([
            {'reasoning': 'choose tools'},
            {'tool_calls': [{'index': 0, 'id': 'a', 'type': 'function', 'function': {'name': 'first', 'arguments': '{"x":'}},
                            {'index': 1, 'id': 'b', 'type': 'function', 'function': {'name': 'second', 'arguments': '{"y":'}}]},
            {'tool_calls': [{'index': 1, 'function': {'arguments': '2}'}},
                            {'index': 0, 'function': {'arguments': '1}'}}]},
        ], finish='tool_calls')
        calls = {x.name: json.loads(x.arguments) for x in response.output if x.type == 'function_call'}
        self.assertEqual(calls, {'first': {'x': 1}, 'second': {'y': 2}})

    async def test_reasoning_only_output_is_preserved(self):
        response = await self.collect([{'reasoning': 'still thinking'}])
        self.assertEqual(response.output[0].content[-1].pure_thinking_str, 'still thinking')

    async def test_normal_provider_endings_preserve_partial_output(self):
        for finish in ['length', 'content_filter']:
            with self.subTest(finish=finish):
                response = await self.collect([{'content': 'unfinished'}], finish=finish)
                self.assertEqual(response.output[0].content[0].text, 'unfinished')

    async def test_stream_without_finish_marker_is_incomplete(self):
        with self.assertRaises(TruncatedStreamError):
            await self.collect([{'content': 'unfinished'}], finish=None)

    async def test_usage_only_terminal_chunk_is_retained(self):
        response = await self.collect([{'reasoning': 'think'}, {'content': 'ok'}], usage=True)
        self.assertEqual(response.usage.total_tokens, 30)


if __name__ == '__main__':
    unittest.main()
