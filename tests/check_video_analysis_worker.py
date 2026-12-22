"""Real owned SQL and local object subprocesses; explicit substitute for media/model CLI."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from todos_media_evidence import media_case
from unittest.mock import patch

import check_director_model_lifecycle as fixtures
from shared import db, discovery_models, media, video_analysis, workspace_projection
from shared.errors import OperationError
from shared.objects import ObjectStore
from v6_research_hooks import OwnedRedis

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'edit-worker'))
from video_analysis_job import Execution


class VideoAnalysisWorker(OwnedRedis,unittest.TestCase):
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    def setUp(self):
        fixtures.DirectorModelLifecycle.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,XIAOBAI_REDIS_PREFIX='analysis-worker-test:'+db.ident()+':')
        environment = patch.dict(os.environ,{'XIAOBAI_BOS_BUCKET':''})
        environment.start();self.addCleanup(environment.stop)
        base = ROOT/'.data/source-review/analysis-worker-tests'
        base.mkdir(parents=True,exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(folder.cleanup);self.root = Path(folder.name)
        self.store = ObjectStore();self.store.local=self.root/'objects'

    def running(self, *, real_clip=False, source_bytes=None):
        scope = self.scope()
        source = self.root/'source.mp4';source.write_bytes(source_bytes or b'owned original bytes')
        if real_clip:
            from shared.process import run
            result = run(['ffmpeg','-hide_banner','-loglevel','error','-y','-f','lavfi',
                '-i','color=c=blue:s=160x120:r=10:d=1','-an','-c:v','libx264','-pix_fmt','yuv420p',str(source)],
                timeout=15,output_limit=65536)
            self.assertEqual(result.returncode,0)
        ref = self.store.put(source)
        asset = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'source.mp4','video/mp4',%s)",
                        (asset,scope[0],db.encode(ref)))
        accepted = video_analysis.submit(*scope,{'action':'create','asset_id':asset,'user_confirmed':True})
        job = media.claim('editing',admission=True)
        workspace = self.root/'first'/scope[0];workspace.mkdir(parents=True)
        return scope,accepted,job,workspace

    def prepare(self,job,root):
        executor = Execution(job,root,self.store,None)
        def cli(command):
            self.assertIn('--prepare-only',command)
            path = root/'runs/_inputs/prepared.mp4';path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(b'owned frozen clip')
            return {'status':'prepared','research_ref_id':'owned','title':'原片','source_url':'','platform':'user_upload',
                    'media_ownership':'user_uploaded','duration_sec':20,'original_duration_sec':20,
                    'analyzed_window':None,'width':320,'height':240,'meta_desc':'','user_upload_id':'owned',
                    'video_path':str(path),'sprite_path':None,'gallery_first_img':None}
        with patch.object(executor,'cli',side_effect=cli) as called:
            prepared = executor.prepare()
            self.assertEqual(called.call_count,1)
        return executor,prepared

    @media_case('reference_analyze')
    def test_actual_uploaded_video_preparation_publishes_original_analysis_progress_without_model(self):
        scope, accepted, job, root = self.running(real_clip=True)
        prepared = Execution(job,root,self.store,None).prepare()
        self.assertEqual(prepared['status'],'prepared')
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                        "AND ref_id=%s AND kind='job.progress' ORDER BY seq LIMIT 8", (scope[0],job['id']))
            events = [db.decode(row['payload']) for row in cur.fetchall()]
            cur.execute('SELECT id FROM discovery_model_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
            self.assertIsNone(cur.fetchone())
        self.assertEqual([row['stage'] for row in events],['reference_analyzing'])
        self.assertEqual(events[0]['job_id'],job['id'])

    @media_case('reference_analyze')
    def test_restart_restores_frozen_bytes_without_reading_new_asset_or_external_source(self):
        scope,accepted,job,root = self.running()
        first,prepared = self.prepare(job,root)
        Path(prepared['video_path']).write_bytes(b'changed temporary bytes')
        with db.tx() as cur:
            cur.execute('UPDATE assets SET object_ref=%s WHERE conversation_id=%s',
                        (db.encode({'sha256':'f'*64,'size':999}),scope[0]))
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(job['id'],))
            recovered = {**job,'payload':cur.fetchone()['payload']}
        second_root = self.root/'recovered'/scope[0];second_root.mkdir(parents=True)
        second = Execution(recovered,second_root,self.store,None)
        with patch.object(second,'cli',side_effect=AssertionError('recovery fetched source again')):
            restored = second.prepare()
        self.assertEqual(Path(restored['video_path']).read_bytes(),b'owned frozen clip')
        self.assertEqual(second.scope['prepared'],first.scope['prepared'])
        with self.assertRaises(db.LeaseLost):
            video_analysis.record_prepared(recovered,{**second.scope['prepared'],'metadata':{'status':'prepared','title':'changed'}},
                                           second.scope['observed_source'])

    @media_case('reference_analyze reference_analyze',claims=2,submissions=6,finishes=6,reserves=2)
    def test_missing_media_is_frozen_and_requires_input_without_model_or_artifact(self):
        for summary,missing in [('链接只返回文字，未能取得视频流。','请上传包含所需片段的本地视频。'),
                                ('该笔记暂未提供可观看画面。','请补充完整分享链接或原始视频。')]:
            with self.subTest(summary=summary):
                scope,accepted,job,root = self.running()
                executor = Execution(job,root,self.store,None)
                metadata = {'status':'metadata_only_cannot_watch','summary':summary,
                            'missing_hard_assets':[missing],'source_url':'https://private.invalid/?token=not-retained'}
                with patch.object(executor,'cli',return_value=metadata) as cli:
                    executor.prepare()
                self.assertEqual(cli.call_count,1)
                self.assertIn('--prepare-only',cli.call_args.args[0])
                self.assertNotIn('source_url',executor.scope['prepared']['metadata'])
                # Another worker restores the committed clarification without fetching
                # the source, loading a model profile or requesting a model.
                resumed_root = root/'resumed';resumed_root.mkdir()
                resumed = Execution(job,resumed_root,self.store,None)
                with patch.object(resumed,'cli',side_effect=AssertionError('source/model replay')), \
                     patch.object(resumed,'profile',side_effect=AssertionError('unused profile read')):
                    result = resumed.run()
                self.assertEqual(result['a2a_state'],'input-required')
                self.assertEqual(result['questions'],[missing])
                payload = {'model':resumed.scope['effective_settings']['model'],'analysis_step':0,'max_tokens':100}
                with self.assertRaises(OperationError) as blocked:
                    discovery_models.reserve(job,'reference_analysis',payload)
                self.assertEqual(blocked.exception.failure.code,'video_analysis_preparation_missing')
                with db.tx() as cur:
                    cur.execute('SELECT id FROM discovery_model_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
                    self.assertIsNone(cur.fetchone())
                self.assertIsNone(job['_analysis_result']['artifact_ref'])
                original_publish = video_analysis.publish
                def rollback(*args,**kwargs):
                    original_publish(*args,**kwargs)
                    raise RuntimeError('owned publish rollback')
                with patch.object(video_analysis,'publish',side_effect=rollback), \
                     self.assertRaisesRegex(RuntimeError,'owned publish rollback'):
                    media.finish(job,result=result,analysis_result=job['_analysis_result'])
                with db.tx() as cur:
                    cur.execute('SELECT result_ref FROM video_analysis_operations WHERE task_id=%s AND revision=1',
                                (accepted['task_id'],))
                    self.assertIsNone(cur.fetchone()['result_ref'])
                self.assertEqual(media.finish(job,result=result,analysis_result=job['_analysis_result']),'completed')
                with self.assertRaises(db.LeaseLost):
                    media.finish(job,result=result,analysis_result=job['_analysis_result'])
                got = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
                self.assertEqual((got['status'],got['a2a_state']),('completed','input-required'))
                self.assertFalse(got['artifact_available']);self.assertTrue(got['result_available'])
                with db.tx() as cur:
                    task = video_analysis.read(cur,scope[0],accepted['task_id'])
                    self.assertEqual(task['artifact_revision'],0)
                    self.assertIsNone(task['artifact_ref'])
                    with self.assertRaises(OperationError):
                        video_analysis.snapshot(cur,{'id':scope[0],'owner_id':task['owner_id']},accepted['task_id'],1)
                for operation in ({'action':'query','question':'画面发生了什么？'},
                                  {'action':'refine','start_sec':0,'end_sec':5}):
                    with self.assertRaises(OperationError) as blocked:
                        video_analysis.submit(*scope,{**operation,'task_id':accepted['task_id'],'expected_revision':1})
                    self.assertEqual(blocked.exception.failure.code,'video_analysis_original_unresolved')

    @media_case('reference_analyze',finishes=1)
    def test_missing_media_cancel_and_late_preparation_do_not_publish_as_completed(self):
        scope,accepted,job,root = self.running()
        executor = Execution(job,root,self.store,None)
        metadata = {'status':'metadata_only_cannot_watch','summary':'未获取原片。','missing_hard_assets':['请上传视频。']}
        with patch.object(executor,'cli',return_value=metadata):
            result = executor.run()
        forged = {**job['_analysis_result'],'artifact_ref':{'sha256':'a'*64,'size':12}}
        with self.assertRaises(OperationError):video_analysis.validate_result(job,forged)
        video_analysis.submit(*scope,{'action':'cancel','task_id':accepted['task_id'],'expected_revision':1})
        self.assertEqual(media.finish(job,result=result,analysis_result=job['_analysis_result']),'cancelled')
        got = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertEqual(got['a2a_state'],'cancelled')
        with self.assertRaises(db.LeaseLost):
            video_analysis.record_prepared(job,executor.scope['prepared'],None)

    @media_case('reference_analyze',finishes=1)
    def test_actual_cli_metadata_only_source_returns_persisted_input_required(self):
        scope = self.scope()
        ref_id = 'ref_url_' + db.ident()
        record = self.root/'reference.json'
        record.write_text(json.dumps({'ref_id':ref_id,'platform':'owned_text_only','title':'原始页面',
                                      'url':'https://example.invalid/owned-reference'}))
        manifest = {'runs/_research/'+ref_id+'.json':self.store.put(record)}
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),scope[0]))
            workspace_projection.replace(cur,scope[0],manifest)
            cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state,ctime) "
                        "VALUES(%s,%s,%s,%s,'available',NOW(6)-INTERVAL 1 DAY)",
                        (scope[0],ref_id,db.ident(),scope[2]))
        accepted = video_analysis.submit(*scope,{'action':'create','ref_id':ref_id,'user_confirmed':True})
        job = media.claim('editing',admission=True)
        root = self.root/'actual-cli'/scope[0];root.mkdir(parents=True)
        executor = Execution(job,root,self.store,None)
        with patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'owned-unused'}):
            result = executor.run()
        self.assertEqual(result['a2a_state'],'input-required')
        self.assertIn('文字元信息',result['summary'])
        self.assertEqual(media.finish(job,result=result,analysis_result=job['_analysis_result']),'completed')
        got = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertEqual(got['a2a_state'],'input-required')
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
            self.assertIsNone(cur.fetchone())

    @media_case('reference_analyze',claims=2,finishes=1)
    def test_missing_media_archive_retry_reuses_frozen_clarification_with_no_model(self):
        scope,accepted,job,root = self.running()
        executor = Execution(job,root,self.store,None)
        metadata = {'status':'metadata_only_cannot_watch','summary':'需要原片画面。','missing_hard_assets':['请补充视频。']}
        with patch.object(executor,'cli',return_value=metadata):executor.prepare()
        with patch.object(executor,'transfer',side_effect=video_analysis.failure('video_analysis_storage_timeout','owned upload timeout')), \
             self.assertRaises(OperationError) as caught:
            executor.run()
        self.assertEqual(caught.exception.failure.side_effect_state,'none')
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_COLLECTION_RETRY_SECONDS':'1'}):
            self.assertTrue(video_analysis.defer_collection(job,caught.exception.failure))
        time.sleep(1.1)
        resumed = media.claim('editing',admission=False)
        self.assertEqual(resumed['id'],job['id'])
        self.assertEqual(resumed['processing_started_at'],job['processing_started_at'])
        fresh_root = root/'archive-retry';fresh_root.mkdir()
        recovered = Execution(resumed,fresh_root,self.store,None)
        with patch.object(recovered,'cli',side_effect=AssertionError('source/model replay')):
            result = recovered.run()
        self.assertEqual(media.finish(resumed,result=result,analysis_result=resumed['_analysis_result']),'completed')
        got = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertEqual(got['a2a_state'],'input-required')

    @media_case('reference_analyze reference_analyze', claims=2, finishes=2)
    def test_original_upload_window_survives_asset_change_and_cold_worker(self):
        from hashlib import sha256
        from live_analysis_workflow import clip, read_objects
        from types import SimpleNamespace
        from v6_workflow_acceptance import snapshot
        source = clip(self.root)
        scope, accepted, first, root = self.running(source_bytes=source)
        executor = Execution(first, root, self.store, None)
        executor.prepare()
        frozen = executor.scope['observed_source']
        self.assertEqual(frozen['object_ref']['sha256'], sha256(source).hexdigest())
        self.assertEqual(frozen['window'], [0,8])
        artifact = {'title':'原片','original_duration_sec':8,'shots':[{'shot_id':'s1'}],
                    'observed_shots':[{'start_sec':0,'end_sec':4,'action':'左侧红方块'},
                                      {'start_sec':4,'end_sec':8,'action':'右侧蓝方块'}]}
        brief = executor.archive({'shots_preview':artifact['shots']}, artifact)
        self.assertEqual(media.finish(first, result=brief, analysis_result=first['_analysis_result']), 'completed')
        with db.tx() as cur:
            task = video_analysis.read(cur,scope[0],accepted['task_id'])
            cur.execute('UPDATE assets SET object_ref=%s WHERE conversation_id=%s AND id=%s',
                        (db.encode({'sha256':'f'*64,'size':999}),scope[0],task['source']['asset_id']))
        revised = video_analysis.submit(*scope,{'action':'refine','task_id':accepted['task_id'],
            'expected_revision':1,'start_sec':2,'end_sec':6,'focus':'颜色切换'})
        second = media.claim('editing', admission=True)
        self.assertEqual(second['id'],revised['job_id'])
        other = self.root / 'cold' / scope[0]
        other.mkdir(parents=True)
        runner = Execution(second, other, self.store, None)
        prepared = runner.prepare()
        self.assertEqual(prepared['analyzed_window'], [2,6])
        self.assertEqual(runner.scope['observed_source'], frozen)
        self.assertAlmostEqual(prepared['duration_sec'],4,delta=.25)
        artifact['analyzed_window'] = [2,6]
        artifact['observed_shots'][0]['start_sec'] = 2
        artifact['observed_shots'][1]['end_sec'] = 6
        brief = runner.archive({'shots_preview':artifact['shots'], 'analyzed_window':[2,6]},artifact)
        self.assertEqual(brief['observed_shots'], [{'start_sec': 2, 'end_sec': 4}, {'start_sec': 4, 'end_sec': 6}])
        self.assertEqual(media.finish(second, result=brief, analysis_result=second['_analysis_result']), 'completed')
        receipts = snapshot(scope[0], task['owner_id'], 'analysis_refine')
        initial, refined = receipts['analysis_steps']
        self.assertEqual(initial['artifact_hash'], refined['parent_hash'])
        self.assertNotEqual(initial['artifact_hash'], refined['artifact_hash'])
        self.assertEqual((refined['start_sec'],refined['end_sec']), ('2','6'))
        flow = SimpleNamespace(uid=task['owner_id'], cid=scope[0], deadline=time.monotonic()+30, directory=self.root)
        with patch('shared.objects.ObjectStore', return_value=self.store):
            read_objects(flow,initial)
            read_objects(flow,refined)
        self.assertEqual(receipts['models'], [])

    @media_case('reference_analyze reference_analyze',claims=2,finishes=2)
    def test_query_loads_only_original_artifact_and_archives_exact_reply(self):
        scope,accepted,job,root = self.running()
        executor,_ = self.prepare(job,root)
        artifact = {'research_ref_id':'owned','title':'原片','duration_sec':20,'original_duration_sec':20,
                    'shots':[{'shot_id':'shot_01','start_sec':0,'end_sec':2,'dialogue':'原句'}]}
        brief = executor.archive({'summary':'首次结果'},artifact)
        self.assertEqual(media.finish(job,result=brief,analysis_result=job['_analysis_result']),'completed')
        video_analysis.submit(*scope,{'action':'query','task_id':accepted['task_id'],'expected_revision':1,'question':'对白是什么？'})
        query = media.claim('editing',admission=True)
        query_root = self.root/'query'/scope[0];query_root.mkdir(parents=True)
        followup = Execution(query,query_root,self.store,None)
        answer = {'answer':'原句','evidence':['shot_01'],'needs_window_refine':False,'suggested_window':None}
        def cli(command):
            self.assertEqual(command[:2],['video-analysis-query','--input'])
            request = json.loads(Path(command[2]).read_text())
            self.assertEqual(request['analysis'],{**artifact,'analysis_task_id':accepted['task_id'],
                                                 'analysis_revision':1,'analysis_job_id':job['id']})
            self.assertEqual(request['question'],'对白是什么？')
            return answer
        with patch.object(followup,'prepare',side_effect=AssertionError('query prepared video')),patch.object(followup,'cli',side_effect=cli):
            result = followup.run()
        self.assertEqual(query['_analysis_result']['artifact_ref'],job['_analysis_result']['artifact_ref'])
        self.assertEqual(media.finish(query,result=result,analysis_result=query['_analysis_result']),'completed')
        stored = video_analysis.submit(*scope,{'action':'get','task_id':accepted['task_id']})
        self.assertEqual(stored['result']['answer'],'原句')
        self.assertEqual(stored['revision'],2)


if __name__ == '__main__':unittest.main()
