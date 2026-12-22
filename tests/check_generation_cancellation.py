"""Real cancellation, lease and settlement races with controlled direct media.

Reference images now require immutable pre-authorized inputs. No cancelled
target may resolve or dispatch a sibling when an earlier result arrives.
"""
import json
import os
import unittest
from unittest.mock import patch

from direct_batch_evidence import DirectBatchCase, batch_case, db, worker
from shared import credit_ledger, direct_execution, direct_inputs, media
from shared.errors import OperationError


class GenerationCancellation(DirectBatchCase):
    @batch_case('image', 2, steps=3, submits=1, downloads=1)
    def test_state_capacity_drains_original_without_cancellation_or_new_sibling(self):
        # The direct worker reserves state before submission. Exhaust the new
        # intent capacity after one request and drain that archived result.
        self.dispatch()
        with patch.dict(os.environ, XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='0'):
            self.dispatch()
            self.assertEqual(self.inspect(), ('running', 0, 980000, 20000))
            with db.tx() as cur:
                cur.execute('SELECT cancel_requested,phase FROM media_jobs WHERE id=%s', (self.jid,))
                self.assertIsNone(cur.fetchone()['cancel_requested'])
                cur.execute("""SELECT payload FROM conversation_events WHERE conversation_id=%s
                               AND kind='job.progress' ORDER BY seq DESC LIMIT 4""", (self.cid,))
                self.assertIn('provider_capacity_wait', str(cur.fetchall()))
            self.dispatch()
        self.assertEqual(self.inspect(), ('running', 1, 980000, 10000))
        self.assertEqual(self.rows()[self.targets[0]]['state'], 'completed')

    def cancelled_edit(self, takeover=False):
        self.mode = 'cancel_during_submit'
        first = self.dispatch()
        ref = self.rows()[self.targets[0]]['result_ref']
        self.assertTrue(ref)
        self.delete_input()
        with patch.object(direct_inputs.InputScope, 'async_load', side_effect=AssertionError) as load:
            self.dispatch()
            if takeover:
                self.dispatch(stale=first)
            self.dispatch()
            load.assert_not_awaited()
        self.assertEqual(self.inspect(), ('cancelled', 1, 990000, 0))
        result = self.result()
        self.assertEqual(result['delivered'], [self.targets[0]])
        self.assertEqual(result['released'], [self.targets[1]])
        self.assertEqual(result['plan_update'], 'unavailable')
        self.assertEqual(self.rows()[self.targets[0]]['result_ref'], ref)
        self.assertEqual([r['status'] for r in result['design_results']], ['completed', 'cancelled'])

    @batch_case('image', 2, steps=3, submits=1, downloads=1, edit=True)
    def test_image_dependency_late_completion_cannot_reopen_cancelled_dag(self):
        self.cancelled_edit()

    @batch_case('image', 2, steps=4, submits=1, downloads=1, edit=True)
    def test_cancelled_image_dependency_stays_closed_after_lease_takeover(self):
        self.cancelled_edit(takeover=True)

    @batch_case('video', 2, steps=1, submits=1, extra=('direct_dispatch.cancel_snapshot',))
    def test_cancel_snapshot_uses_indexed_bounded_queries_and_is_reused(self):
        self.dispatch()
        self.cancel()
        other = db.ident()
        # Isolated query plan check, not a measurement of concurrent requests.
        for page in range(20):
            with db.tx() as cur:
                cur.executemany('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) '
                                'VALUES(%s,%s,%s,%s,%s)',
                                [(other, f'historical-{page*500+n:05d}', 'image', 'history', 'failed')
                                 for n in range(500)])
        job = self.claim()
        args = db.decode(job['payload'])
        batch = worker._batch(job, args)
        statements = []

        def snapshot():
            with db.tx() as cur:
                execute = cur.execute

                def record(sql, params=None):
                    statements.append((sql, params))
                    return execute(sql, params)

                with patch.object(cur, 'execute', side_effect=record):
                    row = media.owned(cur, job, lock=True)
                    self.assertIsNotNone(row['cancel_requested'])
                    items = worker._rows(cur, row, args)
                    originals = {item['target']:direct_execution._original(
                        cur, worker._execution(job, args, batch, item['target'])) for item in items}
                    # Reuse is confined to this one locked snapshot.
                    for _ in range(100):
                        self.assertIsNone(originals[self.targets[1]])
                        original, binding = originals[self.targets[0]]
                        e = worker._execution(job, args, batch, self.targets[0])
                        self.assertEqual(db.decode(binding['binding']), e.binding())
                        self.assertEqual((original['task_id'], original['state']), ('1000', 'accepted'))
                return len(items)

        self.assertEqual(self.call('direct_dispatch.cancel_snapshot', snapshot), 2)
        self.assertEqual(len(statements), 6)
        self.assertEqual(statements[1][1][-1], credit_ledger.MAX_ITEMS+1)
        self.assertEqual([s[0] for s in statements[2:4]], [s[0] for s in statements[4:]])
        for (sql, params), index, limit in zip(statements[:4], (
                'uk_media_id', 'uk_credit_target', 'uk_provider_request', 'uk_direct_target'), (1, 2, 1, 1), strict=True):
            with db.tx() as cur:
                cur.execute('EXPLAIN FORMAT=JSON ' + sql, params)
                block = json.loads(next(iter(cur.fetchone().values())))['query_block']
            table = block.get('table') or block['ordering_operation']['table']
            self.assertIn(table['access_type'], {'const', 'ref', 'range'})
            self.assertEqual(table['key'], index)
            self.assertLessEqual(table['rows_examined_per_scan'], limit)

    @batch_case('image', 1, steps=0, submits=0, extra=('direct_execution.intent',))
    def test_original_recovery_cannot_create_a_missing_attempt(self):
        job = self.claim()
        args = db.decode(job['payload'])
        e = worker._execution(job, args, worker._batch(job, args), self.targets[0])

        def recover():
            with db.tx() as cur:
                return direct_execution.intent(cur, e, recovery_only=True,
                                               authorize=lambda *_:self.fail('authorized new request'))

        with self.assertRaises(OperationError) as error:
            self.call('direct_execution.intent', recover, phase='reconciliation')
        self.assertEqual(error.exception.failure.code, 'direct_identity_conflict')
        self.assertEqual(self.rows(), {})
        self.assertEqual(self.inspect()[3], self.sale.batch.units)


if __name__ == '__main__':
    unittest.main(verbosity=2)
