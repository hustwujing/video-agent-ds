"""Private socket handoff, with a controlled dispatcher only."""
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
import mcp


class Wire(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory()) + '/bridge'
        self.path = path
        bridge = self.enterContext(mcp.Bridge(path, mcp.Handler))
        self.tool = SimpleNamespace(conversation={'session_id':'sid'}, activity=threading.RLock(),
            cid='c', turn='t', root_turn_id='t', root_queued_at=1, trace_id='trace',
            lease='lease', call=Mock(), unsafe_tools={})
        self.enterContext(bridge.use(self.tool))
        self.events = self.enterContext(patch.object(mcp.obs, 'event'))

    def invoke(self, name='fixture', lease='lease'):
        request = dict(jsonrpc='2.0', id='one', session_id='sid', lease=lease,
                       method='tools/call', params=dict(name=name, arguments={}))
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(self.path)
            client.sendall(json.dumps(request).encode()+b'\n')
            with client.makefile('rb') as stream:
                raw = stream.readline()
        self.assertLessEqual(len(raw), mcp.LIMIT)
        reply = json.loads(raw)
        self.assertEqual(reply['id'], 'one')
        result = reply['result']
        self.assertTrue(result['isError'])
        return json.loads(result['content'][0]['text'])

    def test_double_escaping_is_counted_before_success(self):
        self.tool.call.return_value = {'text':'"' * 600000}
        failure = self.invoke()
        self.assertEqual(failure['code'], 'tool_result_too_large')
        self.assertEqual(failure['side_effect_state'], 'unknown')
        self.assertIn('fixture', self.tool.unsafe_tools)
        self.assertFalse(failure['retryable'])
        terminal = [c.kwargs for c in self.events.call_args_list if c.args[0]=='mcp.end']
        self.assertEqual([row['outcome'] for row in terminal], ['unknown'])

    def test_bad_output_is_not_a_bad_input(self):
        for value in (float('nan'), {'bad':object()}, '\ud800', None):
            self.tool.call.return_value = value
            failure = self.invoke('catalog_get')
            self.assertEqual(failure['code'], 'tool_result_invalid')
            self.assertEqual(failure['side_effect_state'], 'none')

    def test_stale_lease_never_dispatches(self):
        failure = self.invoke(lease='stale')
        self.assertEqual(failure['code'], 'tool_lease_expired')
        self.tool.call.assert_not_called()

    def test_timeout_after_dispatch_keeps_unknown(self):
        self.tool.call.side_effect = TimeoutError('private')
        failure = self.invoke()
        self.assertEqual(failure['code'], 'tool_timeout_unknown')
        self.assertEqual(failure['side_effect_state'], 'unknown')
        self.assertNotIn('private', str(failure))
        self.assertIn('fixture', self.tool.unsafe_tools)


class Stdio(unittest.TestCase):
    def test_stdio_does_not_pass_invalid_or_mismatched_replies(self):
        request = dict(jsonrpc='2.0', id='original', method='tools/call')
        line = json.dumps(request).encode()+b'\n'
        for raw, code in [(b'', 'tool_bridge_closed'), (b'{}\n', 'tool_reply_invalid'),
                          (mcp.tool_packet('other', {}), 'tool_reply_mismatch'),
                          (b'{"jsonrpc":"2.0","id":"original","result":{}}\n', 'tool_reply_invalid')]:
            with self.subTest(code=code), patch.object(socket, 'socket') as constructor:
                client = constructor.return_value.__enter__.return_value
                client.makefile.return_value.__enter__.return_value.readline.return_value = raw
                reply = json.loads(mcp.bridge_reply('fixture', request, line))
                self.assertEqual(reply['id'], request['id'])
                failure = json.loads(reply['result']['content'][0]['text'])
                self.assertEqual((failure['code'], failure['side_effect_state']), (code, 'unknown'))
                client.sendall.assert_called_once_with(line)

    def test_stdio_connect_failure_does_not_claim_dispatch(self):
        request = dict(id=1, method='tools/call')
        with tempfile.TemporaryDirectory() as temp:
            reply = json.loads(mcp.bridge_reply(temp+'/missing', request, b'{}\n'))
        failure = json.loads(reply['result']['content'][0]['text'])
        self.assertEqual(failure['side_effect_state'], 'none')
