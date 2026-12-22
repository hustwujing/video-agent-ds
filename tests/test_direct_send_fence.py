"""No SQL or sockets. Initial POST permission ends at the first queued HTTP byte."""
from dataclasses import replace
from pathlib import Path
import sys
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'edit-worker')]

import direct_generation as worker
from shared import db, direct_execution as host, direct_media_http as http
from shared.errors import OperationError
from test_direct_media_adapters import SCOPE, adapter, intents


class Clock(unittest.TestCase):
    def limits(self, lease_us, hold_us):
        cur = Mock()
        cur.fetchone.return_value = dict(lease_us=lease_us, now_us=300_000)
        with patch.object(host, 'monotonic_ns', return_value=17) as now:
            cur.execute.side_effect = lambda *args: now.assert_called_once_with()
            limits = host._send_limits(cur, dict(lease_until='original'), dict(deadline_us=300_000 + hold_us))
            cur.execute.assert_called_once()
            now.assert_called_once_with()
        return limits

    def test_original_database_clock_charges_query_time_against_both_limits(self):
        self.assertEqual(self.limits(188, 7), (188017, 7017))
        self.assertEqual(self.limits(7, 188), (7017, 188017))
        for lease in (0, -1, None):
            with self.assertRaises(db.LeaseLost):
                self.limits(lease, 10)
        for hold in (0, -1):
            with self.assertRaises(OperationError) as error:
                self.limits(10, hold)
            self.assertEqual(error.exception.failure.code, 'direct_hold_closed')


class FirstWrite(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prior = host.Attempt(True, 'submitting', SCOPE, None, None, False, None,
                                  lease_until_ns=101, hold_until_ns=198)
        self.lease = Mock()
        self.clock = self.enterContext(patch.object(worker, 'monotonic_ns', return_value=100))
        self.report = self.enterContext(patch.object(worker, 'report'))
        self.writer = Mock(drain=AsyncMock())
        wire = b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'
        self.reader = Mock(read=AsyncMock(return_value=wire))
        self.connect = self.enterContext(patch('asyncio.open_connection', return_value=(self.reader, self.writer)))
        self.enterContext(patch.object(http, '_address', return_value='127.0.0.1'))
        self.route = adapter('ark-video').route

    async def submit(self):
        compiled = SimpleNamespace(intent=next(intents('ark-video')))
        plan = SimpleNamespace(compile=lambda: compiled, reference=None, intent=compiled.intent)
        deadline = monotonic() + 10
        client = http.HTTPS(self.route, 'https://host.invalid', 'fixture', deadline)
        with patch.object(worker, '_prepare', return_value=(compiled, worker.Step(self.prior, None))):
            await worker.advance(SimpleNamespace(route=self.route), plan, authority=None, registry=None,
                                 transport=client, store=None, root=None, deadline=deadline, allowed_hosts=(),
                                 finalize=None, check_lease=self.lease)

    def no_write(self, reason):
        self.writer.write.assert_not_called()
        self.report.assert_called_once()
        fields = self.report.call_args.kwargs
        self.assertEqual((fields['reason'], fields['error_code'], fields['actual_bytes']),
                         (reason, 'direct_send_fenced', 0))

    async def test_missing_permission_fails_before_connect(self):
        self.prior = replace(self.prior, hold_until_ns=None)
        with self.assertRaises(worker.SendFenced):
            await self.submit()
        self.connect.assert_not_awaited()
        self.no_write('missing_send_limits')

    async def test_commit_already_consumed_hold(self):
        self.prior = replace(self.prior, hold_until_ns=100)
        with self.assertRaises(worker.SendFenced):
            await self.submit()
        self.connect.assert_not_awaited()
        self.no_write('hold_limit')

    async def test_renewal_lost_after_request_preparation(self):
        self.lease.side_effect = (None, db.LeaseLost())
        with self.assertRaises(worker.SendFenced):
            await self.submit()
        self.connect.assert_awaited_once()
        self.writer.transport.abort.assert_called_once()
        self.no_write('renewal_lost')

    async def test_lease_equal_to_cutoff_at_initial_write(self):
        self.clock.side_effect = (100, 101)
        with self.assertRaises(worker.SendFenced):
            await self.submit()
        self.connect.assert_awaited_once()
        self.writer.transport.abort.assert_called_once()
        self.no_write('lease_limit')

    async def test_sync_image_body_and_response_keep_original_transfer_budget(self):
        def revoke(data):
            # Expire both limits and lose the lease as soon as headers go out.
            self.clock.return_value = 199
            self.lease.side_effect = db.LeaseLost()

        self.writer.write.side_effect = revoke
        route = adapter('ark-image').route
        before = Mock(side_effect=lambda: worker._check_send(self.prior, self.lease))
        client = http.HTTPS(route, 'https://host.invalid', 'fixture', monotonic()+10, before_post=before)
        body = b'x' * (http._BLOCK + 1)
        result = await client.send(route, http.Request('POST', '/images/generations', body))
        self.assertEqual(result.body, b'{}')
        self.assertTrue(self.writer.write.call_args_list[0].args[0].startswith(b'POST '))
        self.assertEqual(b''.join(call.args[0] for call in self.writer.write.call_args_list[1:]), body)
        self.reader.read.assert_awaited_once()
        before.assert_called_once_with()
        self.report.assert_not_called()

    async def test_get_never_uses_initial_post_permission(self):
        before = Mock(side_effect=AssertionError('POST only'))
        client = http.HTTPS(self.route, 'https://host.invalid', 'fixture', monotonic()+10, before_post=before)
        result = await client.send(self.route, http.Request('GET', '/tasks/id'))
        self.assertEqual(result.status, 200)
        before.assert_not_called()
