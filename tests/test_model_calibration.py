import asyncio
import base64
import importlib.util
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

from shared.model_calibration import Calibration

spec = importlib.util.spec_from_file_location('calibration_gateway', Path(__file__).resolve().parents[1]/'model-gateway/main.py')
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)


class Estimates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cache = Calibration()
        self.history = [{'role':'user','content':'private text'}]
        self.route = 'deepseek/demo'
        self.enterContext(patch.dict(os.environ, XIAOBAI_GATEWAY_INPUT_CALIBRATION='shadow',
                                     XIAOBAI_GATEWAY_CALIBRATED_ROUTES=self.route))

    async def begin(self, history, size=20000, key='grant', **options):
        return await self.cache.begin(key, {'messages':history, **options}, size, self.route)

    async def test_shadow_and_opt_in(self):
        first = await self.begin(self.history)
        self.cache.finish(first, 1001)
        self.history.append({'role':'assistant','content':'new'})
        second = await self.begin(self.history, 24000)
        self.assertEqual(second.candidate, 1052 + 512 + 2000)
        self.assertTrue(second.matched)
        self.assertFalse(second.applied)
        self.assertNotIn('private', repr(self.cache.entries))
        self.cache.finish(second, 2000)
        os.environ['XIAOBAI_GATEWAY_INPUT_CALIBRATION'] = 'apply'
        third = await self.begin(self.history + [2], 26000)
        self.assertTrue(third.applied)
        self.cache.finish(third, 3000)
        os.environ['XIAOBAI_GATEWAY_CALIBRATED_ROUTES'] = 'other'
        self.assertFalse((await self.begin(self.history + [2,3], 28000)).applied)

    async def test_rewrite_scope_options_and_expiry(self):
        for history, options in [([1,2], {}), (self.history, {}), (self.history+[2], {'key':'other'}),
                                 (self.history+[2], {'tools':['new']}), (self.history+[2], {'size':19998})]:
            self.cache.finish(await self.begin(self.history), 42)
            self.assertFalse((await self.begin(history, **options)).matched)
        self.cache.ttl = 0
        self.cache.finish(await self.begin(self.history), 42)
        self.assertFalse((await self.begin(self.history + [2])).matched)

    async def test_overlapping_and_missing_receipts(self):
        first = await self.begin([1])
        second = await self.begin([1,2])
        self.cache.finish(first, 10)
        self.cache.finish(second, None)
        self.assertFalse((await self.begin([1,2,3])).matched)
        self.cache.capacity = 2
        for i in range(5):
            await self.begin([1], key=str(i))
        self.assertEqual(len(self.cache.entries), 2)
        for opts in [{'size':17*1024**2},{'previous_response_id':'id'}, {'conversation':'id'}]:
            self.assertIsNone(await self.begin([1], **opts))
        self.assertIsNone(await self.begin([1]*4097))
        self.cache.busy = 2
        self.assertIsNone(await self.begin([1]))

    async def test_image_blocks_and_malformed_data(self):
        raw = b'\x89PNG\r\n\x1a\n' + struct.pack('>I4sII',13,b'IHDR',1024,1024) + bytes(12000)
        encoded = base64.b64encode(raw).decode()
        for block in [{'type':'image','source':{'type':'base64','media_type':'image/png','data':encoded}},
                      {'type':'input_image','image_url':'data:image/png;base64,'+encoded}]:
            ticket = await self.begin([{'content':[block]}], len(encoded)+200)
            self.assertEqual(ticket.full, 4196)
            self.assertFalse(ticket.applied)
        plain = await self.begin([{'content':encoded}])
        self.assertEqual(plain.full, plain.legacy)
        self.assertIsNone(await self.begin([{'content':[{'type':'input_image','image_url':'data:image/png;base64,?'}]}]))

    def test_unweighted_inputs_and_incomplete_receipts(self):
        for metrics in [dict(input_tokens=100, cache_read_input_tokens=200, cache_creation_input_tokens=20),
                        dict(input_tokens=320, input_tokens_details={'cached_tokens':100}),
                        dict(input_tokens=320, prompt_cache_hit_tokens=300, prompt_cache_miss_tokens=20)]:
            usage = gateway.StreamUsage()
            usage.usage = metrics
            usage.terminal = True
            self.assertIsNone(usage.logical_input())
            usage.usage['output_tokens'] = 5
            self.assertEqual(usage.logical_input(), 320)
            self.assertLess(usage.charged(), 320)
            usage.parse_failures = 1
            self.assertIsNone(usage.logical_input())

    async def test_reserialized_history_and_responses(self):
        first = await self.cache.begin('codex', {'input':[1]}, 8000, 'codex/demo')
        self.cache.finish(first, 100)
        second = await self.cache.begin('codex', {'input':[1, 'a'*1200]}, 8100, 'codex/demo')
        self.assertTrue(second.matched)
        self.assertGreaterEqual(second.candidate, 105 + 512 + 600)
        self.cache.finish(second, 8000)
        third = await self.cache.begin('codex', {'input':[1, 'a'*1200, 3]}, 8160, 'codex/demo')
        self.assertEqual(third.candidate, third.legacy)

    async def test_disabled_and_cancelled_compute_retains_slot_until_finished(self):
        from threading import Event
        gate, started = Event(), Event()
        compute = self.cache.compute

        def delayed(*args):
            started.set()
            gate.wait(3)
            return compute(*args)

        with patch.object(self.cache, 'compute', delayed):
            task = asyncio.create_task(self.begin([1]))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(self.cache.busy, 1)
            finally:
                gate.set()
        async with asyncio.timeout(2):
            while self.cache.busy:
                await asyncio.sleep(.01)
        self.assertFalse((await self.begin([1,2])).matched)
        os.environ['XIAOBAI_GATEWAY_INPUT_CALIBRATION'] = 'off'
        self.assertIsNone(await self.begin([1,2,3]))

    def test_usage_after_stop_before_eof_and_error(self):
        usage = gateway.StreamUsage()
        usage.feed(b'data: {"type":"message_stop"}\n')
        self.assertIsNone(usage.logical_input())
        usage.feed(b'data: {"usage":{"input_tokens":80,"output_tokens":6}}\n')
        self.assertEqual(usage.logical_input(), 80)
        self.assertEqual(usage.charged(), 86)
        usage.feed(b'data: {"type":"response.failed"}\n')
        self.assertIsNone(usage.logical_input())
