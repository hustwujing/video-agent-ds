"""Isolated MySQL model-budget and cancellation checks; no cloud calls."""
import unittest
import os
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import check_v4_discovery_queue as fixtures
from shared import db, media, discovery_models as models
from shared.errors import Cancelled, Failure, OperationError


class AnalysisModels(unittest.TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def running(self):
        self.job('reference_analyze')
        return media.claim('editing', admission=True)

    def test_four_segments_and_completed_reuse(self):
        job = self.running()
        payloads = [{'segment':i, 'max_tokens':4096} for i in range(4)]
        for payload in payloads:
            token, _ = models.reserve(job, 'reference_analysis', payload)
            models.receipt(job['id'], token, result={'shots':[payload['segment']]})
        self.assertEqual(models.reserve(job, 'reference_analysis', payloads[0]), (None, {'shots':[0]}))
        with self.assertRaises(OperationError) as raised:
            models.reserve(job, 'reference_analysis', {'segment':4, 'max_tokens':4096})
        self.assertEqual(raised.exception.failure.code, 'discovery_model_budget')

    def test_unknown_and_cancellation_preserve_original_identity(self):
        job = self.running()
        payload = {'segment':0, 'max_tokens':4096}
        token, _ = models.reserve(job, 'reference_analysis', payload)
        for item in (payload, {'segment':1, 'max_tokens':4096}):
            with self.assertRaises(OperationError): models.reserve(job, 'reference_analysis', item)
        models.receipt(job['id'], token, failure=Failure('unknown', 'unknown', 'submission', side_effect_state='unknown'))
        with db.tx() as cur:
            media.cancel(cur, job['conversation_id'], job['id'])
        models.receipt(job['id'], token, result={'shots':['original']})
        with self.assertRaises(Cancelled): models.reserve(job, 'reference_analysis', {'segment':1,'max_tokens':4096})
        with db.tx() as cur:
            cur.execute('SELECT state,response FROM discovery_model_attempts WHERE job_id=%s ORDER BY id LIMIT 5', (job['id'],))
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['state'], 'completed')
        self.assertEqual(db.decode(rows[0]['response']), {'shots':['original']})

    def test_independent_connections_cannot_duplicate_segment(self):
        job = self.running()
        barrier = Barrier(2)
        def submit():
            barrier.wait(timeout=5)
            try: return models.reserve(job,'reference_analysis',{'segment':0,'max_tokens':4096})[0]
            except OperationError: return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _:submit(), range(2)))
        self.assertEqual(sum(token is not None for token in tokens),1)

    def test_analysis_cannot_use_search_budget(self):
        with self.assertRaises(db.LeaseLost):
            models.reserve(self.running(),'responses',{'max_tokens':200})

    def test_analysis_uses_original_extended_deadline_and_transport_remainder(self):
        job = self.running()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 180 SECOND WHERE id=%s', (job['id'],))
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID':job['id'], 'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
            result = models.invoke('reference_analysis', {'max_tokens':4096},
                lambda _: {'remaining':models.remaining_timeout(3600)})
        self.assertTrue(710 < result['remaining'] <= 720)
        self.assertEqual(models.remaining_timeout(3600), 3600)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 901 SECOND WHERE id=%s', (job['id'],))
        with self.assertRaises(OperationError) as raised:
            models.reserve(job,'reference_analysis',{'max_tokens':4096,'segment':2})
        self.assertEqual(raised.exception.failure.code,'discovery_timeout')

    def test_discovery_deadline_remains_120_seconds(self):
        self.job('image_search');job=media.claim('discovery', admission=True)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET started_at=NOW(6)-INTERVAL 180 SECOND WHERE id=%s', (job['id'],))
        with self.assertRaises(OperationError) as raised:
            models.reserve(job,'responses',{'max_tokens':200})
        self.assertEqual(raised.exception.failure.code,'discovery_timeout')


if __name__ == '__main__':
    unittest.main(verbosity=2)
