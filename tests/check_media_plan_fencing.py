"""Owned SQL/Redis and real plan CLI; no model or provider submission."""
import os
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
import check_source_plan_tools as plans
from shared import db, library_paths, media
from shared.workspace import read_state
from v6_research_hooks import OwnedRedis, research_evidence


EXPECTED_ERRORS = {
    'test_queued_and_running_pair_rejects_plan_changes_before_cli': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_queued_and_running_pair_rejects_plan_changes_before_cli',
        'min_count': 8, 'max_count': 8, 'expected_data_by_event': {
            'tool.end': {'result_count': 0},
            'tool.correction.allowed': {'failed_attempt': 1, 'retry_limit': 5},
        },
    }],
    'test_pair_arriving_after_actual_compilation_blocks_publish_and_cold_retry_uses_original': [{
        'code': 'invalid_input', 'phase': 'input_validation',
        'injection_point': 'test_pair_arriving_after_actual_compilation_blocks_publish_and_cold_retry_uses_original',
        'min_count': 2, 'max_count': 2, 'expected_data_by_event': {
            'tool.end': {'result_count': 0},
            'tool.correction.allowed': {'failed_attempt': 1, 'retry_limit': 5},
        },
    }],
}


class MediaPlanFencing(OwnedRedis, lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        lab.RealMySQL.setUpClass.__func__(cls)
        try:
            OwnedRedis.setUpClass.__func__(cls)
        except BaseException:
            lab.RealMySQL.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            OwnedRedis.tearDownClass.__func__(cls)
        finally:
            lab.RealMySQL.tearDownClass.__func__(cls)

    tool = plans.SourcePlanTools.tool
    workspace = plans.SourcePlanTools.workspace

    def setUp(self):
        plans.SourcePlanTools.setUp(self)
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_REDIS_URL': self.redis_url,
            'XIAOBAI_REDIS_PREFIX': 'media-plan-fence:' + db.ident() + ':',
            'XIAOBAI_MEDIA_OWNER_CONCURRENCY': '2',
        }))

    def pair(self):
        source = self.folder / 'owned-original.mp4'
        source.write_bytes(b'owned bytes; this case does not execute video analysis')
        asset = db.ident()
        reference = self.store.put(source)
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) "
                        "VALUES(%s,%s,'original.mp4','video/mp4',%s)",
                        (asset, self.cid, db.encode(reference)))
        analysis = media.submit(self.cid, self.lease, self.tid, 'reference_analyze', None,
                                {'asset_id': asset, 'user_confirmed': True})
        search = media.submit(self.cid, self.lease, self.tid, 'image_search', None,
                              {'query': '独立的舞台照明参考'})
        return [analysis['job_id'], search['job_id']]

    def assert_original(self, before, jobs):
        self.assertEqual(self.workspace(), before)
        with db.tx() as cur:
            cur.execute('SELECT path,object_ref FROM conversation_workspace_files '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 64', (self.cid,))
            self.assertEqual({row['path']: db.decode(row['object_ref']) for row in cur.fetchall()}, before)
            cur.execute('SELECT id,turn_id,payload FROM media_jobs WHERE conversation_id=%s '
                        'AND is_deleted=0 ORDER BY pk_id LIMIT 3', (self.cid,))
            rows = cur.fetchall()
            self.assertEqual([row['id'] for row in rows], jobs)
            for row in rows:
                self.assertEqual(row['turn_id'], self.tid)
                scope = db.decode(row['payload'])['_workspace']
                self.assertEqual(scope['base'], before)
                self.assertEqual(scope['job_id'], row['id'])
                self.assertEqual(scope['conversation_id'], self.cid)
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 1', (self.tid,))
            self.assertIsNone(cur.fetchone())
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='plan.updated' LIMIT 1", (self.cid,))
            self.assertIsNone(cur.fetchone())

    def cancel_pair(self, jobs):
        with db.tx() as cur:
            for job in jobs:
                media.cancel(cur, self.cid, job)

    @research_evidence({'media.submit': 2, 'media.claim': 2, 'media.cancel': 2,
                        'media.finish': 2, 'tools.plan_init': 2, 'tools.plan_patch': 2})
    def test_queued_and_running_pair_rejects_plan_changes_before_cli(self):
        before = self.workspace()
        jobs = self.pair()
        with library_paths.bound(self.folder / 'templates'):
            for state in ('queued', 'running'):
                if state == 'running':
                    claimed = [media.claim('editing', admission=True), media.claim('discovery', admission=True)]
                    self.assertEqual([job['id'] for job in claimed], jobs)
                for name, args in (
                    ('plan_init', {'blueprint': 'free_create', 'topic': '改成另一场景'}),
                    ('plan_patch', {'run_id': self.run, 'stage': 'post_audio', 'payload': {'expect_audio': False}}),
                ):
                    tool = self.tool(state + '-' + name)
                    with patch.object(tool, 'cli', side_effect=AssertionError('active media must block CLI')):
                        with self.assertRaisesRegex(ValueError, '请等当前媒体任务结束'):
                            tool.call(name, args)
                self.assert_original(before, jobs)
        self.cancel_pair(jobs)
        for job in claimed:
            self.assertEqual(media.finish(job, result={}), 'cancelled')
        with db.tx() as cur:
            cur.execute('SELECT running_count FROM media_owner_usage WHERE owner_id=%s', (self.uid,))
            self.assertEqual(cur.fetchone()['running_count'], 0)
            cur.execute('SELECT active_count FROM queue_admission_usage WHERE owner_id=%s '
                        "AND category IN ('editing','discovery') LIMIT 2", (self.uid,))
            self.assertTrue(all(row['active_count'] == 0 for row in cur.fetchall()))

    @research_evidence({'media.submit': 2, 'media.cancel': 2, 'tools.plan_patch': 2})
    def test_pair_arriving_after_actual_compilation_blocks_publish_and_cold_retry_uses_original(self):
        before = self.workspace()
        jobs = []
        def arrived():
            jobs.extend(self.pair())
        args = {'run_id': self.run, 'stage': 'post_audio', 'payload': {'expect_audio': False}}
        with library_paths.bound(self.folder / 'templates'):
            losing = self.tool('compiled-before-pair', arrived)
            with self.assertRaisesRegex(ValueError, '工作区已更新'):
                losing.call('plan_patch', args)
            self.assertEqual(len(jobs), 2)
            self.assert_original(before, jobs)
            self.cancel_pair(jobs)
            recovered = self.tool('cold-after-original-pair')
            recovered.call('plan_patch', args)
        self.assertEqual(read_state(recovered.root, self.run)['plan_version'], 2)
        self.assertFalse(read_state(recovered.root, self.run)['post_assembly']['expect_audio'])
        with db.tx() as cur:
            cur.execute('SELECT call_key FROM tool_receipts WHERE turn_id=%s LIMIT 2', (self.tid,))
            self.assertEqual(len(cur.fetchall()), 1)
            cur.execute('SELECT id,status FROM media_jobs WHERE conversation_id=%s ORDER BY pk_id LIMIT 3', (self.cid,))
            self.assertEqual(cur.fetchall(), [{'id': job, 'status': 'cancelled'} for job in jobs])


if __name__ == '__main__':
    unittest.main(verbosity=2)
