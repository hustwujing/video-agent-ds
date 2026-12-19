"""Owned MySQL analysis identities and recovery; no live model requests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import time
import unittest
from todos_media_evidence import media_case
from unittest.mock import patch

import check_director_model_lifecycle as fixtures
from shared import db, discovery_models, media, video_analysis
from shared.errors import Failure, OperationError
from v6_research_hooks import OwnedRedis


def publication(job):
    """Metadata-only fixture; this test does not claim object-store validation."""
    with db.tx() as cur:
        cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(job['id'],))
        scope = db.decode(cur.fetchone()['payload'])['_analysis']
    return {'task_id':scope['task_id'],'revision':scope['revision'],'job_id':job['id'],
            'artifact_ref':scope['artifact_ref'] or {'sha256':'b'*64,'size':512},
            'result_ref':{'sha256':'c'*64,'size':128},
            'observed_source':scope['observed_source']}


class VideoAnalysisLifecycle(OwnedRedis,unittest.TestCase):
    def setUp(self):
        fixtures.DirectorModelLifecycle.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,XIAOBAI_REDIS_PREFIX='analysis-lifecycle-test:'+db.ident()+':')
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    @media_case('reference_analyze',claims=2,requests_expected=1,reserves=4)
    def test_archive_recovery_is_original_running_job_and_cannot_create_model_calls(self):
        scope, accepted, job, payload = self.running()
        original, _ = discovery_models.reserve(job, 'reference_analysis', payload)
        discovery_models.receipt(job['id'], original, result={'original': 'response'})
        failure = Failure('video_analysis_storage_timeout', 'temporary archive timeout',
                          'video_analysis', 'collect original', False, 'completed')
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_COLLECTION_RETRY_SECONDS':'1'}):
            self.assertTrue(video_analysis.defer_collection(job, failure))
        with self.assertRaises(db.LeaseLost):
            video_analysis.defer_collection(job, failure)
        with db.tx() as cur:
            cur.execute('SELECT status,lease,started_at,collection_retries,payload FROM media_jobs WHERE id=%s', (job['id'],))
            saved = cur.fetchone()
            self.assertEqual((saved['status'], saved['lease'], saved['collection_retries']), ('running', None, 1))
            self.assertTrue(db.decode(saved['payload'])['_analysis']['recovery_only'])
        time.sleep(1.1)
        resumed = media.claim('editing', admission=False)
        self.assertEqual(resumed['id'], accepted['job_id'])
        self.assertEqual(resumed['processing_started_at'], job['processing_started_at'])
        self.assertEqual(discovery_models.reserve(resumed, 'reference_analysis', payload), (None, {'original': 'response'}))
        for changed in ({**payload, 'analysis_step': 1}, {**payload, 'input': 'changed'}):
            with self.assertRaises(OperationError) as error:
                discovery_models.reserve(resumed, 'reference_analysis', changed)
            self.assertEqual(error.exception.failure.code, 'video_analysis_recovery_request_missing')
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 5', (job['id'],))
            self.assertEqual(cur.fetchall(), [{'request_key': original}])
        state = video_analysis.submit(*scope, {'action':'get', 'task_id': accepted['task_id']})
        self.assertEqual((state['revision'], state['status']), (1, 'running'))

    @media_case('reference_analyze',requests_expected=1,reserves=1)
    def test_archive_recovery_does_not_requeue_unknown_cancelled_or_exhausted(self):
        _, _, job, payload = self.running()
        failure = Failure('video_analysis_storage_timeout', 'temporary', 'video_analysis', '', False, 'completed')
        original, _ = discovery_models.reserve(job, 'reference_analysis', payload)
        self.assertFalse(video_analysis.defer_collection(job, failure))
        discovery_models.receipt(job['id'], original, result={'original': 'response'})
        for clause in ('collection_retries=30', 'collection_retries=0,cancel_requested=NOW(6)',
                       'cancel_requested=NULL,started_at=NOW(6)-INTERVAL 1 DAY'):
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET ' + clause + ' WHERE id=%s', (job['id'],))
            self.assertFalse(video_analysis.defer_collection(job, failure))
        with db.tx() as cur:
            cur.execute('SELECT lease,status FROM media_jobs WHERE id=%s', (job['id'],))
            self.assertEqual(cur.fetchone(), {'lease':job['lease'], 'status':'running'})

    def running(self):
        scope = self.scope()
        asset = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'owned.mp4','video/mp4',%s)",
                        (asset,scope[0],db.encode({'sha256':'a'*64,'size':1024})))
        accepted = video_analysis.submit(*scope, {'action':'create','asset_id':asset,'user_confirmed':True})
        job = media.claim('editing', admission=True)
        self.assertEqual(accepted['job_id'],job['id'])
        video_analysis.record_prepared(job,{'metadata':{'status':'prepared'},
            'files':{'runs/_inputs/owned.mp4':{'sha256':'a'*64,'size':1024}}},
            {'object_ref':{'sha256':'a'*64,'size':1024},'window':[0,20]})
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(job['id'],))
            frozen = db.decode(cur.fetchone()['payload'])['_analysis']
        payload = {'model':frozen['effective_settings']['model'],'analysis_step':0,'max_tokens':200,'input':'original'}
        return scope, accepted, job, payload

    @media_case('reference_analyze',requests_expected=1,reserves=4)
    def test_concurrent_original_step_submits_once_and_recovery_reuses_response(self):
        _, _, job, payload = self.running()
        barrier = Barrier(2)
        def reserve():
            barrier.wait(timeout=5)
            try:return discovery_models.reserve(dict(job),'reference_analysis',payload)[0]
            except OperationError as error:
                self.assertEqual(error.failure.side_effect_state,'unknown')
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _:reserve(),range(2)))
        self.assertEqual(sum(item is not None for item in results),1)
        original = next(item for item in results if item)
        discovery_models.receipt(job['id'], original, result={'original':'response'})
        self.assertEqual(discovery_models.reserve(job,'reference_analysis',payload),(None,{'original':'response'}))
        with self.assertRaises(OperationError) as raised:
            discovery_models.reserve(job,'reference_analysis',{**payload,'input':'reencoded'})
        self.assertEqual(raised.exception.failure.code,'video_analysis_step_changed')
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 5',(job['id'],))
            self.assertEqual(cur.fetchall(),[{'request_key':original}])

    @media_case('reference_analyze',requests_expected=1,reserves=3)
    def test_removed_model_keeps_original_read_but_blocks_next_segment(self):
        _, _, job, payload = self.running()
        key,_ = discovery_models.reserve(job,'reference_analysis',payload)
        discovery_models.receipt(job['id'],key,result={'original':True})
        with patch.object(video_analysis.agent_settings,'read_policy',return_value={'allowed_models':[]}):
            self.assertEqual(discovery_models.reserve(job,'reference_analysis',payload),(None,{'original':True}))
            with self.assertRaises(OperationError) as raised:
                discovery_models.reserve(job,'reference_analysis',{**payload,'analysis_step':1})
        self.assertEqual(raised.exception.failure.code,'video_analysis_model_removed')

    @media_case('reference_analyze',requests_expected=1,reserves=2,submissions=2)
    def test_unknown_blocks_changed_step_and_new_operation(self):
        scope, accepted, job, payload = self.running()
        key,_ = discovery_models.reserve(job,'reference_analysis',payload)
        discovery_models.receipt(job['id'],key,failure=Failure('owned_unknown','未知','video_analysis','核对原请求',False,'unknown'))
        with self.assertRaises(OperationError) as raised:
            discovery_models.reserve(job,'reference_analysis',{**payload,'analysis_step':1})
        self.assertEqual(raised.exception.failure.side_effect_state,'unknown')
        with self.assertRaises(OperationError):
            video_analysis.submit(*scope,{'action':'query','task_id':accepted['task_id'],'expected_revision':1,'question':'原片细节？'})

    @media_case('reference_analyze',requests_expected=1,reserves=2)
    def test_slot_and_attempt_rollback_together_before_any_remote_request(self):
        _, _, job, payload = self.running()
        from pymysql.cursors import DictCursor as Cursor
        original = Cursor.execute
        def execute(cur, statement, *args, **kwargs):
            if statement.startswith('INSERT INTO discovery_model_attempts'):
                raise RuntimeError('injected attempt insert rollback')
            return original(cur,statement,*args,**kwargs)
        with patch.object(Cursor,'execute',execute):
            with self.assertRaisesRegex(RuntimeError,'injected attempt'):
                discovery_models.reserve(job,'reference_analysis',payload)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(db.decode(cur.fetchone()['payload'])['_analysis']['slots'],{})
        self.assertIsNotNone(discovery_models.reserve(job,'reference_analysis',payload)[0])

    @media_case('reference_analyze reference_analyze reference_analyze',submissions=5,claims=2,finishes=2)
    def test_create_query_refine_freeze_source_and_keep_every_revision(self):
        scope, accepted, job, _ = self.running()
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(job['id'],))
            frozen = db.decode(cur.fetchone()['payload'])['_analysis']
        self.assertEqual(frozen['video_recommendation'],dict(model='paiwo-v7',min_sec=3,max_sec=60))
        result = publication(job)
        self.assertEqual(media.finish(job,result={'summary':'原解析'},analysis_result=result),'completed')
        query = {'action':'query','task_id':accepted['task_id'],'expected_revision':1,'question':'有几个人？'}
        first = video_analysis.submit(*scope,query)
        self.assertEqual(video_analysis.submit(*scope,query),first)
        self.assertEqual(first['revision'],2)
        query_job = media.claim('editing',admission=True)
        self.assertEqual(media.finish(query_job,result={'answer':'依据不足'},analysis_result=publication(query_job)),'completed')
        refine = {'action':'refine','task_id':accepted['task_id'],'expected_revision':2,'start_sec':4,'end_sec':8}
        with self.assertRaises(OperationError):video_analysis.submit(*scope,{**refine,'end_sec':21})
        refined = video_analysis.submit(*scope,refine)
        self.assertEqual(refined['revision'],3)
        with db.tx() as cur:
            task = video_analysis.read(cur,scope[0],accepted['task_id'])
            self.assertEqual(task['artifact_revision'],1)
            self.assertEqual(task['reserved_calls'],9)
            self.assertEqual(task['observed_source'],result['observed_source'])
            cur.execute('SELECT revision,artifact_ref,result_ref FROM video_analysis_operations WHERE task_id=%s ORDER BY revision LIMIT 5',(accepted['task_id'],))
            versions = cur.fetchall()
        self.assertEqual([row['revision'] for row in versions],[1,2,3])
        self.assertTrue(all(versions[index]['result_ref'] for index in (0,1)))
        original = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id'],'revision':1})
        self.assertEqual(original['result'],{'summary':'原解析'})
        from shared import scriptwriters, storyboards
        brief = {'production_mode':'script','research_ref_id':accepted['task_id'],'research_revision':1}
        writer = scriptwriters.prepare(scope[0],scope[2],scope[1],{'action':'create','brief':brief})
        board = storyboards.prepare(scope[0],scope[2],scope[1],{'action':'create','brief':'依据原片分镜','context':brief})
        self.assertEqual(writer['analysis_snapshot'],board['analysis_snapshot'])
        self.assertEqual(writer['analysis_snapshot']['revision'],1)
        self.assertEqual(writer['analysis_snapshot']['artifact_ref'],result['artifact_ref'])
        with self.assertRaises(OperationError):
            scriptwriters.prepare(scope[0],scope[2],scope[1],{'action':'create','brief':{**brief,'research_revision':3}})
        other = self.scope()
        with self.assertRaises(OperationError):video_analysis.submit(*other,{'action':'get','task_id':accepted['task_id']})
        with self.assertRaises(OperationError):
            scriptwriters.prepare(other[0],other[2],other[1],{'action':'create','brief':brief})

    @media_case('reference_analyze',finishes=1)
    def test_cancel_retains_original_artifact_without_advancing_task(self):
        scope, accepted, job, _ = self.running()
        video_analysis.submit(*scope,{'action':'cancel','task_id':accepted['task_id'],'expected_revision':1})
        self.assertEqual(media.finish(job,result={},analysis_result=publication(job)),'cancelled')
        with db.tx() as cur:
            task = video_analysis.read(cur,scope[0],accepted['task_id'])
            self.assertIsNone(task['artifact_ref'])
        stored = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertTrue(stored['artifact_available'])
        self.assertEqual(stored['status'],'cancelled')

    @media_case('reference_analyze',finishes=1)
    def test_missing_archival_cannot_publish_completed(self):
        scope, accepted, job, _ = self.running()
        self.assertEqual(media.finish(job,result={'summary':'不能冒充归档成功'}),'failed')
        stored = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertEqual(stored['result']['error']['code'],'video_analysis_result_missing')
        self.assertFalse(stored['artifact_available'])


if __name__ == '__main__':unittest.main()
