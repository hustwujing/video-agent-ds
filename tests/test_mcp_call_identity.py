"""Real bridge log correlation; controlled tools make no external requests."""
from concurrent.futures import ThreadPoolExecutor
import json
import logging
from threading import Barrier
import unittest

from shared import telemetry as obs
from shared.errors import Failure, OperationError
from mcp import call_tool


class CallIdentity(unittest.TestCase):
    def setUp(self):
        obs.configure()
        self.events = []
        events = self.events
        class Capture(logging.Handler):
            def emit(self, record):
                events.append(json.loads(record.getMessage()))
        handler = Capture()
        obs.log.addHandler(handler)
        self.addCleanup(obs.log.removeHandler, handler)

    def test_parallel_calls_have_distinct_paired_identity_without_context_leak(self):
        barrier = Barrier(2)
        class Tool:
            def call(self, name, arguments):
                barrier.wait(timeout=5)
                obs.event('tool.observed', operation=name)
                return {'ready': True}
        def invoke(index):
            with obs.bind(conversation_id='owned-' + str(index)):
                result = call_tool(Tool(), {'name':'catalog_get', 'arguments':{'call_id':'untrusted'}})
                self.assertNotIn('call_id', obs.context.get())
                return result
        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(invoke, range(2))), [{'ready':True}] * 2)
        ids = set()
        for index in range(2):
            rows = [row for row in self.events if row.get('conversation_id') == 'owned-' + str(index)]
            self.assertEqual([row['event'] for row in rows], ['mcp.start','tool.observed','mcp.end'])
            self.assertEqual(len({row['call_id'] for row in rows}), 1)
            self.assertEqual(rows[-1]['outcome'], 'completed')
            self.assertRegex(rows[0]['call_id'], r'^[0-9a-f]{32}$')
            ids.add(rows[0]['call_id'])
        self.assertEqual(len(ids), 2)

    def test_unknown_original_call_retains_side_effect_state_and_identity(self):
        class Tool:
            def call(self, *_):
                raise OperationError(Failure('model_outcome_unknown', '原请求待核对',
                    'reconciliation', '查询原请求', False, 'unknown'))
        with obs.bind(call_id='trusted-original', conversation_id='owned-unknown'):
            value = call_tool(Tool(), {'name':'catalog_get', 'arguments':{}})
        self.assertEqual(value['__mcp_error__']['side_effect_state'], 'unknown')
        rows = [row for row in self.events if row.get('conversation_id') == 'owned-unknown']
        self.assertEqual([row['event'] for row in rows], ['mcp.start','mcp.end'])
        self.assertEqual({row['call_id'] for row in rows}, {'trusted-original'})
        self.assertEqual(rows[-1]['outcome'], 'unknown')
        self.assertEqual(rows[-1]['error_phase'], 'reconciliation')
        self.assertEqual(rows[-1]['result_count'],0)
        self.assertEqual(rows[-1]['side_effect_state'], 'unknown')


if __name__ == '__main__':
    unittest.main()
