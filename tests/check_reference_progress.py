"""Actual child pipe and owned SQL progress; no provider or model requests."""
import json
import os
import sys
import unittest
from todos_progress_evidence import observe_progress
from unittest.mock import patch

import check_v4_discovery_queue as fixtures
from shared import business, db, media, process
from shared.child_progress import ReferenceProgress
from v6_research_hooks import OwnedRedis


class ReferenceProgressSQL(OwnedRedis, unittest.TestCase):
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def setUp(self):
        fixtures.DiscoveryQueue.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,
                          XIAOBAI_REDIS_PREFIX='reference-progress:' + db.ident() + ':')

    def claimed(self, kind='reference_discover'):
        ident = self.job(kind)
        job = media.claim('discovery' if kind == 'reference_discover' else 'editing', admission=True)
        self.assertEqual(job['id'], ident)
        return job

    def events(self, job):
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                        "AND ref_id=%s AND kind='job.progress' ORDER BY seq LIMIT 20",
                        (job['conversation_id'], job['id']))
            return [db.decode(row['payload']) for row in cur.fetchall()]

    def test_real_pipe_flood_is_coalesced_before_sql_and_cannot_publish_completion(self):
        job = self.claimed()
        observe_progress(self, job, 3, 3)
        progress = ReferenceProgress(job, 'reference-discover')
        script = '''import json,sys
for stage in ['reference_search']*1000+['reference_images','reference_fallback','reference_decompose','completed']:
    print('[PROGRESS] '+json.dumps({'stage':stage,'job_id':'forged','message':'private-content',
          'reasoning_content':'private-thought','percent':100}),file=sys.stderr,flush=True)
print('done')
'''
        with patch.object(media, 'progress', wraps=media.progress) as calls:
            result = process.run([sys.executable, '-u', '-c', script], timeout=5,
                output_limit=512*1024, on_stderr=lambda line:business._forward_child_line(
                    line, 'reference-discover', job, progress=progress))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls.call_count, 3)
        events = self.events(job)
        self.assertEqual([row['stage'] for row in events],
                         ['reference_searching', 'reference_collecting', 'reference_analyzing'])
        self.assertTrue(all(row['job_id'] == job['id'] for row in events))
        self.assertNotIn('private-', json.dumps(events))
        self.assertTrue(all(row.get('percent') is None for row in events))
        with db.tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s', (job['id'],))
            self.assertEqual(cur.fetchone()['status'], 'running')

    def test_upload_analysis_stage_reaches_sql_and_old_lease_or_cancel_cannot_write(self):
        job = self.claimed('reference_analyze')
        observe_progress(self, job, 3, 1)
        ReferenceProgress(job, 'reference-analyze')({'stage':'reference_analyze'})
        self.assertEqual(self.events(job)[-1]['stage'], 'reference_analyzing')
        original = self.events(job)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (db.ident(), job['id']))
        late = ReferenceProgress(job, 'reference-analyze')
        with self.assertRaises(db.LeaseLost):
            late({'stage':'reference_media'})
        late({'stage':'reference_decompose'})
        self.assertEqual(self.events(job), original)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease=%s,cancel_requested=NOW(6) WHERE id=%s',
                        (job['lease'], job['id']))
        ReferenceProgress(job, 'reference-analyze')({'stage':'reference_media'})
        self.assertEqual(self.events(job), original)


if __name__ == '__main__':
    unittest.main()
