"""Owned MySQL: pair admission, two completions, cancellation and atomic merge."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
from threading import Barrier
import unittest
from todos_media_evidence import media_case
from unittest.mock import patch

import check_director_model_lifecycle as fixtures
from shared import db, media, workspace_projection
from check_video_analysis_lifecycle import publication
from v6_research_hooks import OwnedRedis


def ref(value):return {'sha256': value * 64, 'size': 10}


class MediaWorkspace(OwnedRedis, unittest.TestCase):
    def setUp(self):
        fixtures.DirectorModelLifecycle.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,
                          XIAOBAI_REDIS_PREFIX='media-workspace-test:'+db.ident()+':')
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    def pair(self):
        scope = self.scope()
        cid, lease, turn = scope
        asset = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'clip.mp4','video/mp4',%s)",
                        (asset, cid, db.encode(ref('a'))))
        analysis = media.submit(cid, lease, turn, 'reference_analyze', None,
                                {'asset_id': asset, 'user_confirmed': True})
        search = media.submit(cid, lease, turn, 'image_search', None, {'query':'独立服装参考'})
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_OWNER_CONCURRENCY':'2'}):
            jobs = [media.claim('editing', admission=True), media.claim('discovery', admission=True)]
        self.assertEqual([job['id'] for job in jobs], [analysis['job_id'], search['job_id']])
        return scope, jobs

    def snapshot(self, cid):
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s', (cid,))
            workspace = db.decode(cur.fetchone()['workspace']) or {}
            cur.execute('SELECT path,object_ref FROM conversation_workspace_files '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 20', (cid,))
            projection = {row['path']:db.decode(row['object_ref']) for row in cur.fetchall()}
        self.assertEqual(workspace, projection)
        return workspace

    @media_case('reference_analyze image_search',claims=2,finishes=2)
    def test_two_worker_completions_merge_and_release_each_original_queue_slot(self):
        scope, jobs = self.pair()
        barrier = Barrier(2)
        def finish(index):
            barrier.wait(timeout=5)
            return media.finish(jobs[index], result={}, manifest={f'runs/_research/result-{index}.json':ref(str(index))},
                                analysis_result=publication(jobs[index]) if index==0 else None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(finish, range(2))), ['completed', 'completed'])
        self.assertEqual(len(self.snapshot(scope[0])), 2)
        with db.tx() as cur:
            cur.execute('SELECT running_count FROM media_owner_usage WHERE owner_id=%s', (jobs[0]['owner_id'],))
            self.assertEqual(cur.fetchone()['running_count'], 0)
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='media' LIMIT 3", (scope[0],))
            self.assertEqual(len(cur.fetchall()), 2)
            cur.execute("SELECT active_count FROM queue_admission_usage WHERE owner_id=%s AND category IN ('editing','discovery') LIMIT 2", (jobs[0]['owner_id'],))
            self.assertTrue(all(row['active_count'] == 0 for row in cur.fetchall()))

    @media_case('reference_analyze image_search',claims=2,finishes=2)
    def test_conflict_retains_original_result_and_manifest_without_overwriting_peer(self):
        scope, jobs = self.pair()
        path = 'runs/_research/shared.json'
        self.assertEqual(media.finish(jobs[0], result={}, manifest={path:ref('a')},analysis_result=publication(jobs[0])), 'completed')
        original = {'error': {'code':'model_unknown', 'side_effect_state':'unknown'}}
        self.assertEqual(media.finish(jobs[1], result=original, manifest={path:ref('b')}, failed=True), 'failed')
        self.assertEqual(self.snapshot(scope[0]), {path:ref('a')})
        with db.tx() as cur:
            cur.execute('SELECT result,draft_workspace FROM media_jobs WHERE id=%s', (jobs[1]['id'],))
            row = cur.fetchone()
        self.assertEqual(db.decode(row['draft_workspace']), {path:ref('b')})
        result = db.decode(row['result'])
        self.assertEqual(result['error'], original['error'])
        self.assertEqual(result['publication_error']['code'], 'media_workspace_conflict')
        from shared.errors import Failure
        conflict = Failure('media_workspace_conflict','','workspace_publish',side_effect_state='completed')
        for state in ('none','accepted','completed','unknown'):
            diagnostic = media._publication_diagnostic(conflict,{'code':'private text','side_effect_state':state})
            self.assertEqual(diagnostic['side_effect_state'],state)
            self.assertNotIn('original_error_code',diagnostic)

    @media_case('reference_analyze image_search',claims=2,finishes=3)
    def test_cancel_and_stale_lease_cannot_affect_sibling_result(self):
        scope, jobs = self.pair()
        with db.tx() as cur:self.assertEqual(media.cancel(cur, scope[0], jobs[0]['id']), 'cancelling')
        self.assertEqual(media.finish(jobs[0], result={}), 'cancelled')
        media.finish(jobs[1], result={}, manifest={'runs/_research/search.json':ref('b')})
        with self.assertRaises(db.LeaseLost):media.finish(jobs[0], result={}, manifest={'runs/_research/late.json':ref('a')})
        self.assertEqual(self.snapshot(scope[0]), {'runs/_research/search.json':ref('b')})

    @media_case('reference_analyze image_search image_search',claims=2,submissions=7)
    def test_third_same_kind_disabled_and_host_field_injection_are_rejected(self):
        scope, _ = self.pair()
        for kind, args in [('image_search', {'query':'第三个任务'}),
                           ('video_read', {'asset_id':db.ident()}),
                           ('image_search', {'query':'注入', '_workspace':{'protocol':1}})]:
            with self.assertRaises(ValueError):media.submit(*scope, kind, None, args)
        other = self.scope()
        media.submit(*other, 'image_search', None, {'query':'第一个搜索'})
        with self.assertRaises(ValueError):media.submit(*other, 'reference_discover', None, {'query':'第二个搜索'})
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_RESEARCH_PARALLEL_ENABLED':'0'}):
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (other[0],))
                from shared.media_workspace import admit
                with self.assertRaises(ValueError):admit(cur, other[0], 'reference_analyze')

    @media_case('reference_analyze image_search',claims=0,submissions=4)
    def test_director_same_batch_pair_keeps_original_yield_and_blocks_third(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
        from tools import Tools
        cid, lease, turn = self.scope()
        tool = object.__new__(Tools)
        tool.cid, tool.lease, tool.turn = cid, lease, turn
        tool.background_job = None;tool.background_jobs = {}
        asset = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'clip.mp4','video/mp4',%s)",
                        (asset, cid, db.encode(ref('a'))))
        args = {'asset_id':asset, 'user_confirmed':True}
        first = tool.submit('reference_analyze', None, args)
        self.assertEqual(tool.submit('reference_analyze', None, args), first)
        second = tool.submit('image_search', None, {'query':'独立素材'})
        self.assertEqual(tool.background_job, first['job_id'])
        self.assertEqual(set(tool.background_jobs), {first['job_id'],second['job_id']})
        with self.assertRaises(ValueError):tool.submit('image_search', None, {'query':'不能加第三个'})
        self.assertEqual(tool.submit('image_search', None, {'query':'独立素材'}), second)

    @media_case('reference_analyze image_search',claims=2,finishes=2)
    def test_projection_failure_rolls_back_job_queue_workspace_and_receipt(self):
        scope, jobs = self.pair()
        with patch.object(workspace_projection, 'apply_changes', side_effect=RuntimeError('injected rollback')):
            with self.assertRaisesRegex(RuntimeError, 'injected rollback'):
                media.finish(jobs[0], result={}, manifest={'runs/_research/a.json':ref('a')},analysis_result=publication(jobs[0]))
        self.assertEqual(self.snapshot(scope[0]), {})
        with db.tx() as cur:
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s', (jobs[0]['id'],))
            self.assertEqual(cur.fetchone(), {'status':'running','lease':jobs[0]['lease']})
            cur.execute('SELECT running_count FROM media_owner_usage WHERE owner_id=%s', (jobs[0]['owner_id'],))
            self.assertEqual(cur.fetchone()['running_count'], 2)
        self.assertEqual(media.finish(jobs[0], result={}, manifest={'runs/_research/a.json':ref('a')},analysis_result=publication(jobs[0])), 'completed')

    @media_case('reference_analyze reference_discover',submissions=3,finishes=1)
    def test_duplicate_analysis_and_discovery_never_reset_active_candidate(self):
        cid, lease, turn = self.scope()
        discovery = db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE turns SET created_at=NOW(6) WHERE id=%s', (turn,))
            manifest = {'runs/_research/original-ref.json':ref('a')}
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),cid))
            workspace_projection.replace(cur,cid,manifest)
            cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,ctime) "
                        "VALUES(%s,'original-ref',%s,%s,NOW(6)-INTERVAL 1 DAY)", (cid, discovery, turn))
        args = {'ref_id':'original-ref','user_confirmed':True}
        original = media.submit(cid, lease, turn, 'reference_analyze', None, args)
        self.assertEqual(media.submit(cid, lease, turn, 'reference_analyze', None, args), original)
        media.submit(cid, lease, turn, 'reference_discover', None, {'query':'独立搜索'})
        job = media.claim('discovery', admission=True)
        media.finish(job, result={'video_candidates':[{'ref_id':'original-ref'}]}, manifest={})
        with db.tx() as cur:
            cur.execute("SELECT state,analysis_job_id,discovery_job_id FROM reference_candidates WHERE conversation_id=%s AND ref_id='original-ref'", (cid,))
            self.assertEqual(cur.fetchone(), {'state':'analyzing', 'analysis_job_id':original['job_id'], 'discovery_job_id':discovery})

    @media_case('reference_analyze image_search',claims=2,finishes=2)
    def test_deleted_parent_retains_original_results_without_publishing_or_rewriting_candidate(self):
        scope, jobs = self.pair()
        candidate = 'deleted-parent-reference'
        with db.tx() as cur:
            payload = db.decode(jobs[0]['payload'])
            payload['ref_id'] = candidate
            cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s', (db.encode(payload),jobs[0]['id']))
            cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state,analysis_job_id) "
                        "VALUES(%s,%s,%s,%s,'analyzing',%s)", (scope[0],candidate,jobs[1]['id'],scope[2],jobs[0]['id']))
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(scope[0],))
            sequence = cur.fetchone()['next_seq']
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(scope[0],))
        original = {'summary':'原任务已经返回，不重新解析'}
        manifest = {'runs/_research/original.json':ref('a')}
        self.assertEqual(media.finish(jobs[0],result=original,manifest=manifest,
            outputs=[('original.json','application/json',ref('a'))],analysis_result=publication(jobs[0])), 'completed')
        # Failure/receipt paths can finish without a workspace manifest, too.
        self.assertEqual(media.finish(jobs[1],result={'summary':'原搜索结果'},
            outputs=[('search.png','image/png',ref('b'))]), 'completed')
        with db.tx() as cur:
            cur.execute('SELECT workspace,next_seq FROM conversations WHERE id=%s',(scope[0],))
            row = cur.fetchone()
            self.assertEqual(db.decode(row['workspace']),{})
            self.assertEqual(row['next_seq'],sequence)
            cur.execute("SELECT id FROM assets WHERE conversation_id=%s AND name IN ('original.json','search.png') LIMIT 2",(scope[0],))
            self.assertFalse(cur.fetchall())
            cur.execute('SELECT state,analysis_job_id FROM reference_candidates WHERE conversation_id=%s AND ref_id=%s',(scope[0],candidate))
            self.assertEqual(cur.fetchone(),{'state':'analyzing','analysis_job_id':jobs[0]['id']})
            cur.execute('SELECT result,draft_workspace FROM media_jobs WHERE id=%s',(jobs[0]['id'],))
            row = cur.fetchone()
            self.assertEqual(db.decode(row['result']),original)
            self.assertEqual(db.decode(row['draft_workspace']),manifest)
            cur.execute('SELECT running_count FROM media_owner_usage WHERE owner_id=%s',(jobs[0]['owner_id'],))
            self.assertEqual(cur.fetchone()['running_count'],0)

    @media_case('reference_analyze image_search',claims=2,finishes=1)
    def test_deleted_parent_cannot_bypass_retained_manifest_budget(self):
        scope, jobs = self.pair()
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(scope[0],))
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_WORKSPACE_MANIFEST_BYTES':'1024'}):
            outcome = media.finish(jobs[1],result={'summary':'原搜索已结束'},
                manifest={'runs/_research/large.json':{'sha256':'a'*64,'size':1,'unexpected':'x'*2048}})
        self.assertEqual(outcome,'failed')
        with db.tx() as cur:
            cur.execute('SELECT result,draft_workspace FROM media_jobs WHERE id=%s',(jobs[1]['id'],))
            row = cur.fetchone()
            self.assertEqual(db.decode(row['draft_workspace']),{})
            self.assertEqual(db.decode(row['result'])['publication_error']['code'],'media_workspace_byte_limit')


if __name__ == '__main__':unittest.main()
