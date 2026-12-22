"""Disposable MySQL, real Studio reads and durable progress. No live submissions."""
import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from api import studio
from shared import db, media, generation_progress
import check_provider_deletion as fixtures


class GenerationStages(unittest.TestCase):
    setUp = fixtures.ProviderDeletion.setUp
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def test_takeover_cannot_retry_unconfirmed_submission(self):
        job, _ = self.fixture(state=None, running=True)
        env = dict(XIAOBAI_MEDIA_JOB_ID=job['id'], XIAOBAI_MEDIA_JOB_LEASE=job['lease'])

        def interrupted(cmd):
            raise InterruptedError()

        with patch.dict(os.environ, env), self.assertRaises(InterruptedError):
            fixtures.ProviderDeletion.submit(self, 'mountain-take', interrupted)
        env['XIAOBAI_MEDIA_JOB_LEASE'] = db.ident()
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET lease=%s WHERE id=%s", (env['XIAOBAI_MEDIA_JOB_LEASE'], job['id']))
        with patch.dict(os.environ, env):
            result = fixtures.ProviderDeletion.submit(self, 'mountain-take', lambda _: self.fail('duplicate POST'))
        self.assertEqual(result['error']['code'], 'SUBMISSION_UNKNOWN')
        progress = studio.job_status(job['conversation_id'], job['id'], job['owner_id'])['progress']
        self.assertEqual(progress['stage'], 'provider_unconfirmed')

    def test_stage_read_is_scoped_and_indexed(self):
        job, _ = self.fixture(state=None, running=True)
        cid, jid, uid = job['conversation_id'], job['id'], job['owner_id']

        def current():
            return studio.job_status(cid, jid, uid)['progress']

        self.assertEqual(current()['stage'], 'preparing')
        with self.assertRaises(HTTPException):
            studio.job_status(cid, jid, db.ident())
        media.progress(job, 'provider_submitting', item_id='shot_01')
        self.assertEqual(current()['stage'], 'provider_submitting')
        media.progress(job, 'provider_accepted', item_id='shot_01')
        media.progress(job, 'provider_waiting', item_id='shot_01', percent=20)
        first = current()
        self.assertEqual(first['percent'], 20)
        media.progress(job, 'provider_unconfirmed', item_id='shot_02')
        self.assertNotIn('percent', current())
        media.progress(job, 'provider_waiting', item_id='shot_01', percent=30)
        self.assertEqual(current()['stage_started_at'], first['stage_started_at'])
        media.progress(job, 'provider_status_unavailable', item_id='shot_01', message='private')
        latest = current()
        self.assertGreater(latest['stage_started_at'], first['stage_started_at'])
        self.assertNotIn('private', str(latest))
        self.assertEqual(latest['item_id'], 'shot_01')
        with db.tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as seen:
                self.assertEqual(generation_progress.latest(cur, cid, jid), latest)
                seen.assert_called_once()
                sql, args = seen.call_args.args
            cur.execute('EXPLAIN ANALYZE ' + sql, args)
            plan = cur.fetchone()['EXPLAIN']
            self.assertIn('ix_event_ref', plan)
            self.assertIn('rows=1 loops=1', plan)
            self.assertNotIn('Sort:', plan)
            self.assertNotIn('Table scan', plan)
        media.progress(job, 'artifact_verifying', item_id='shot_01')
        media.progress(job, 'workspace_preparing')
        latest = current()
        self.assertEqual(latest['stage'], 'artifact_verifying')
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s", (jid,))
        self.assertEqual(current(), latest)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='cancelled',phase='done' WHERE id=%s", (jid,))
        self.assertEqual(current(), {'stage': 'cancelled'})


if __name__ == '__main__':
    unittest.main()
