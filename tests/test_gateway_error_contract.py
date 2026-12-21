"""Isolated gateway fault injection. No real model, user or database."""
import asyncio
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

spec = importlib.util.spec_from_file_location('fault_gateway', Path(__file__).resolve().parents[1]/'model-gateway/main.py')
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


class GatewayErrors(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_cannot_prevent_original_settlement(self):
        upstream, client = AsyncMock(), AsyncMock()
        upstream.aclose.side_effect = RuntimeError('private')
        with patch.object(gateway.model_requests, 'finish') as finish:
            self.assertTrue(await gateway.complete(upstream,client,'original',state='rejected',actual=0,code='model_throttled'))
        finish.assert_called_once_with('original',state='rejected',actual_tokens=0,error_code='model_throttled')
        client.aclose.assert_awaited_once()

    async def exchange(self, body, sse=False, estimate=None):
        async def chunks():
            yield body
        upstream = Mock(status_code=200, headers={'content-type':'text/event-stream' if sse else 'application/json'},
                        aiter_bytes=chunks, is_success=True)
        stream = gateway.ModelStream(upstream,None,'original',asyncio.get_running_loop().time()+2,estimate=estimate)
        with patch.object(gateway,'complete',AsyncMock(return_value=True)) as finish:
            output = b''.join([chunk async for chunk in stream.fragments()])
        self.assertEqual(output, body)
        finish.assert_awaited_once()
        return finish.call_args.kwargs

    async def test_failure_with_usage_is_not_clean_success(self):
        result = await self.exchange(b'{"status":"failed","error":{"code":"busy"},"usage":{"total_tokens":8}}')
        self.assertEqual(result,dict(state='completed',actual=8,code='model_response_failed'))

    async def test_nested_stream_error_retains_terminal_and_reason(self):
        result = await self.exchange(b'data: {"type":"response.incomplete","response":{"usage":{"total_tokens":7}}}\n\n', True)
        self.assertEqual(result,dict(state='completed',actual=7,code='model_response_incomplete'))

    async def test_ambiguous_stream_error_never_releases_request(self):
        result = await self.exchange(b'data: {"type":"error","error":{"code":"busy"}}\n\n', True)
        self.assertEqual(result,dict(state='unknown',actual=None,code='model_stream_error'))

    async def test_invalid_usage_does_not_refund_preallocation(self):
        for metrics in [dict(input_tokens=-1,output_tokens=4),dict(input_tokens=True,output_tokens=1),
                        dict(input_tokens=1,output_tokens=2,input_tokens_details={'cached_tokens':20}),
                        dict(input_tokens=10**42,output_tokens=2)]:
            usage = gateway.StreamUsage()
            usage.terminal = True
            usage.usage = metrics
            self.assertIsNone(usage.charged())

    async def test_calibration_failure_cannot_hide_committed_reply(self):
        with patch.object(gateway.calibration,'finish',side_effect=RuntimeError('private')):
            result = await self.exchange(b'{"usage":{"input_tokens":8,"output_tokens":2}}',estimate=Mock())
        self.assertEqual(result,dict(state='completed',actual=10,code=None))

    async def test_identity_failure_cannot_replace_known_429(self):
        async def body():
            yield b'{"model":"fixture","messages":[]}'
        request = Mock(headers={},stream=body)
        client = AsyncMock()
        client.build_request = Mock()
        client.send.return_value = Mock(status_code=429, headers={'request-id':'fixture-id'})
        with patch.dict(gateway.os.environ, XIAOBAI_GATEWAY_DEEPSEEK_UPSTREAM='https://example.invalid',
                        XIAOBAI_GATEWAY_DEEPSEEK_KEY='dummy'), \
                patch.object(gateway, 'grant',return_value=('job','execution','digest','fixture')), \
                patch.object(gateway.calibration, 'begin',AsyncMock(return_value=None)), \
                patch.object(gateway.model_requests,'reserve',return_value={'request_id':'original','allowed_output':10}), \
                patch.object(gateway.model_requests,'record_identity',side_effect=RuntimeError('private')), \
                patch.object(gateway.httpx,'AsyncClient',return_value=client), \
                patch.object(gateway,'complete',AsyncMock(return_value=True)) as finish:
            reply = await gateway.forward('deepseek','messages',request)
        self.assertEqual(reply.status_code,429)
        self.assertEqual(reply.headers['x-xiaobai-model-error'],'model_throttled')
        self.assertEqual(finish.call_args.kwargs,dict(state='rejected',actual=0,code='model_throttled'))
        client.send.assert_awaited_once()

    async def test_in_progress_json_usage_is_not_terminal(self):
        result = await self.exchange(b'{"status":"in_progress","usage":{"total_tokens":8}}')
        self.assertEqual(result,dict(state='unknown',actual=None,code='model_outcome_unknown'))

    async def test_conflicting_cache_formats_are_not_charged(self):
        result = await self.exchange(b'{"usage":{"input_tokens":8,"cache_read_input_tokens":4,"input_tokens_details":{"cached_tokens":1}}}')
        self.assertEqual(result,dict(state='completed',actual=None,code='model_usage_unconfirmed'))
