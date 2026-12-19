"""Real SQL/file/thread batch scheduling with a controlled provider, no paid calls."""
from collections import Counter
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from shared import db, provider
import check_provider_deletion
from v6_generation_process_evidence import batch_evidence, observed_logs, call


class GenerationBatch(unittest.TestCase):
    setUp = check_provider_deletion.ProviderDeletion.setUp
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def exercise_unresolved(self,kind,capacity=False):
        job,_=self.fixture(state=None,running=True)
        with self.batch_job(job) as evidence:
            self._exercise_unresolved(job, kind, capacity, evidence)

    def _exercise_unresolved(self, job, kind, capacity, evidence):
        from generation_fixtures import authorize
        with db.tx() as cur:frozen=authorize(cur,job['id'],['one'],domain=kind,phase='design' if kind=='image' else 'smoke')
        if capacity:self.fixture(state='unknown')
        calls=[]
        def upstream(command):
            calls.append(command)
            reply={'ok':False,'error':{'code':'UPSTREAM_ERROR','message':'temporary upstream failure token=PRIVATE_TOKEN'}}
            receipt={'node_id':77,'billing':{'credits_charged':2},'token':'private-credential',
                     'prompt':'private input','unexpected':'not a receipt field',
                     'detail':'nested cause credential: "PRIVATE VALUE"'}
            if kind=='video':reply['error']['data']=receipt
            else:reply['data']=receipt
            return reply
        item={'prompt':'A quiet landscape','ref_images':[],
              'adapter_routes':{tier:{'model':frozen['generation_settings']['model'],'params':{}} for tier in ('primary','fallback_1','fallback_2')}}
        if kind=='video':item.update(shot_id='one',duration_sec=4,shot_state='generate')
        else:item['design_id']='one'
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
                patch.object(orchestrator,'RUNS_ROOT',Path(folder)), \
                patch.object(executor,'default_updream_runner',upstream), \
                patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease'],
                                       'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'1' if capacity else '30'}), \
                observed_logs() as logged:
            state={'schema_version':'video_agent.run_state/v6','shooting_ruleset':orchestrator.SHOOTING_RULESET,
                   'run_id':'isolated-unresolved','video_shots':[item] if kind=='video' else [],
                   'design_image_stage':[item] if kind=='image' else []}
            executor.save_run_state(state)
            # Even an adapter policy permitting retries/fallback cannot override the ledger.
            policy={'error_handling_policy':{'switch_fallback_new_key':['SUBMISSION_UNKNOWN','PROVIDER_CAPACITY']}}
            for _ in range(2):
                def invoke():
                    if kind == 'video':
                        return executor._execute_single_video_shot('isolated-unresolved',Path(folder),item,policy,'isolated',False,upstream)
                    return executor._execute_single_design_image('isolated-unresolved',Path(folder),item,'16:9',policy,'isolated',False,upstream)
                result = call(evidence, 'generation.' + kind, invoke,
                    lambda value: {'result_category': value['status'], 'result_count':len(value['attempts']),
                        'failure': {'error_code':value['error']['code'],
                                    'error_phase':'admission' if capacity else 'reconciliation',
                                    'side_effect_state':'none' if capacity else 'unknown',
                                    'reason':'capacity_exhausted' if capacity else 'original_submission_unconfirmed'}},
                    phase='submission')
                self.assertEqual(result['status'],'halted')
                self.assertEqual(result['error']['code'],'PROVIDER_CAPACITY' if capacity else 'SUBMISSION_UNKNOWN')
                self.assertEqual(len(result['attempts']),1)
                self.assertEqual(result['attempts'][0]['route'],'primary')
            self.assertEqual(len(calls),0 if capacity else 1)
            with db.tx() as cur:
                cur.execute('SELECT state,task_id,receipt FROM provider_attempts WHERE job_id=%s LIMIT 4',(job['id'],));rows=list(cur.fetchall())
            for row in rows:row['receipt']=db.decode(row['receipt']) or {}
            if not capacity:
                original = rows[0]['receipt'].pop('generation_input_ref')
                from shared.generation_inputs import restore
                body = restore(original,job['id'],provider.request_key(job['id'],kind,'one','primary'),kind,'one','primary')
                self.assertEqual(body['model'],frozen['generation_settings']['model'])
                self.assertEqual(body['prompt'],item['prompt'])
                if kind == 'video':
                    from shared.video_policy import identity
                    self.assertEqual(rows[0]['receipt'].pop('video_input'), identity(body))
            self.assertEqual(rows,[] if capacity else [{'state':'unknown','task_id':None,
                'receipt':{'node_id':77,'credits_charged':2}}])
            events=[json.loads(row.getMessage()) for row in logged]
            if not capacity:
                end=next(row for row in events if row['event']=='provider.submit.end')
                self.assertEqual(end['request_key'],provider.request_key(job['id'],kind,'one','primary'))
                self.assertEqual((end['provider_node_id'],end['tier']),(77,'primary'))
                self.assertIn('nested cause',end['reason']);self.assertNotIn('PRIVATE',end['reason'])
                self.assertLessEqual(len(end['reason']),280)
            if evidence:
                def route():
                    self.assertEqual([row['name'] for row in evidence.calls], ['generation.' + kind] * 2)
                    self.assertEqual([row['route'] for row in result['attempts']], ['primary'])
                    return {'matched_count': len(evidence.calls), 'expected_count': 2}
                def no_duplicates():
                    count = 0 if capacity else 1
                    self.assertEqual(len(calls), count)
                    self.assertEqual(len(rows), count)
                    self.assertEqual(len([row for row in events if row['event']=='provider.submit.start']), count)
                    return {'submit_count': len(calls), 'resource_count': len(rows)}
                def identity():
                    key = provider.request_key(job['id'], kind, 'one', 'primary')
                    if not capacity:
                        self.assertEqual(calls[0][calls[0].index('--idempotency-key')+1], key)
                    with db.tx() as cur:
                        cur.execute('SELECT request_key,conversation_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2', (job['id'],))
                        actual = list(cur.fetchall())
                    self.assertEqual(actual, [] if capacity else [{'request_key':key,'conversation_id':job['conversation_id'],'state':'unknown'}])
                    return {'matched_count':len(actual),'expected_count':0 if capacity else 1}
                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('no_duplicate_side_effects', no_duplicates)
                evidence.assertion('original_identity_preserved', identity)


    @batch_evidence()
    def test_unknown_video_submission_never_switches_route_or_resubmits(self):
        self.exercise_unresolved('video')

    @batch_evidence()
    def test_unknown_image_submission_never_switches_route_or_resubmits(self):
        self.exercise_unresolved('image')

    @batch_evidence(jobs=2)
    def test_full_provider_budget_never_switches_video_or_image_route(self):
        self.exercise_unresolved('video',capacity=True)
        self.exercise_unresolved('image',capacity=True)

    def collection_summary(self, value):
        results = value['video_results'] or value['design_results']
        codes = {row['error']['code'] for row in results}
        if codes == {'PROVIDER_PENDING'}:
            return {'result_category':'original_pending', 'result_count':len(results)}
        if codes == {'TASK_FAILED','PROVIDER_PENDING'}:
            self.assertEqual(sum(row['error']['code']=='TASK_FAILED' for row in results), 1)
            return {'result_category':'failed_original_siblings_drained','result_count':len(results),
                    'failed_attempt':1}
        self.assertEqual(codes, {'COLLECTION_FAILED'})
        return {'result_category':'original_receipts_pending', 'result_count':len(results),
                'failure':{'error_code':results[0]['error']['code'],'error_phase':'collection',
                           'side_effect_state':'completed','reason':'original_artifact_not_collected'}}

    def exercise_pending(self, *, collected=False, cancelled=False, preaccepted=True, kind="video", dependent=False, missing_refs=False,
                         fatal=False, worker_counts=(1, 2)):
        names = ('harbor', 'garden', 'snowfield', 'station', 'orchard', 'island', 'forest')
        job, _ = self.fixture(state=None, running=True)
        with self.batch_job(job) as evidence:
            self._exercise_pending(job, names, evidence, collected=collected, cancelled=cancelled,
                preaccepted=preaccepted, kind=kind, dependent=dependent, missing_refs=missing_refs,
                fatal=fatal, worker_counts=worker_counts)

    def _exercise_pending(self, job, names, evidence, *, collected, cancelled, preaccepted,
                          kind, dependent, missing_refs, fatal, worker_counts):
        rounds = []
        with db.tx() as cur:
            from generation_fixtures import authorize
            frozen = authorize(cur,job['id'],list(names),domain=kind,phase='design' if kind=='image' else 'batch')
            for name in names if preaccepted else ():
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id) "
                            "VALUES(%s,%s,%s,%s,%s,%s,%s)",
                            (job['id'], provider.request_key(job['id'], kind, name, 'primary'), kind,
                             name, job['conversation_id'], 'completed' if collected else 'accepted', 'original-' + name))
            if cancelled:
                cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
        calls = Counter()
        submissions = Counter()
        lock = threading.Lock()
        active = peak = 0

        def upstream(cmd):
            nonlocal active, peak
            if 'generate' in cmd:
                self.assertFalse(preaccepted)
                key = cmd[cmd.index('--idempotency-key') + 1]
                name = next(name for name in names if provider.request_key(job['id'], kind, name, 'primary') == key)
                with lock:
                    submissions[name] += 1
                return {'ok': True, 'data': {'task_id': 'original-' + name, 'status': 'running'}}
            self.assertEqual(cmd[-3:-1], ['task', 'get'])
            self.assertIn(cmd[-1], {'original-' + name for name in names})
            with lock:
                active += 1
                peak = max(peak, active)
                calls[cmd[-1]] += 1
            try:
                time.sleep(.01)
                if fatal and cmd[-1] == 'original-' + sorted(names)[0]:
                    return {'ok': True, 'data': {'task_id': cmd[-1], 'status': 'failed',
                                                'error': {'code': 'TASK_FAILED', 'message': '原任务执行失败'}}}
                return {'ok': True, 'data': {'task_id': cmd[-1], 'status': 'running'}}
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
                patch.object(orchestrator, 'RUNS_ROOT', Path(folder)), \
                patch.object(executor, 'default_updream_runner', upstream), \
                patch.object(executor, 'preprocess_run_media', return_value={}):
            state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'isolated-batch', 'phase': 'PLAN', 'resolution': '720p', 'aspect_ratio': '16:9',
                     'updream_project_id': 'isolated', 'credits_spent': 0, 'design_image_stage': [],
                     'video_shots': [{'shot_id': name, 'shot_state': 'generate', 'duration_sec': 4,
                                     'status': 'pending', 'prompt': 'A quiet landscape', 'ref_images': [],
                                     'adapter_routes': {'primary': {'model': frozen['generation_settings']['model'], 'params': {}}}}
                                    for name in names], 'summary': {}, 'budget': {}}
            if kind == 'image':
                state['design_image_stage'] = [dict(item, design_id=item['shot_id']) for item in state['video_shots']]
                for item in state['design_image_stage']:
                    del item['shot_id']
                state['video_shots'] = []
                if dependent:
                    for item in state['design_image_stage'][1:]:
                        item['depends_on_design_id'] = names[0]
            if missing_refs:
                for item in state['design_image_stage'] or state['video_shots']:
                    item['ref_images'] = [{'stage_ref': 'missing-original-reference'}]
                    item['require_source_refs'] = True
            executor.save_run_state(state)
            phase = 'design' if kind == 'image' else 'batch'
            orchestrator.authorize_run_generation('isolated-batch',phase,list(names))
            with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease'],
                    'XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT': '8' if kind == 'image' else '0',
                    'XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT': '0' if kind == 'image' else '8',
                    'XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE': '20' if kind == 'image' else '0',
                    'XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE': '0' if kind == 'image' else '20'}):
                for workers in worker_counts:
                    calls.clear()
                    peak = 0
                    progress = io.StringIO()
                    with redirect_stderr(progress):
                        result = call(evidence, 'generation.batch', lambda: executor.run_generation(
                            'isolated-batch', phase=phase, shot_ids=list(names), runner=upstream, max_concurrency=workers),
                            self.collection_summary, phase='collection')
                    self.assertEqual(calls, Counter({'original-' + name: 1 for name in names}))
                    self.assertLessEqual(peak, workers)
                    if kind == 'image':self.assertEqual(peak, workers)
                    self.assertEqual(len(result['design_results' if kind=='image' else 'video_results']), len(names))
                    self.assertFalse(result['ok'])
                    self.assertEqual(result['execution_mode'],'parallel' if workers>1 else 'single')
                    events = [json.loads(line.removeprefix('[PROGRESS] ')) for line in progress.getvalue().splitlines()
                              if line.startswith('[PROGRESS] ')]
                    batch = [event for event in events if event['stage'] == ('design_progress' if kind=='image' else 'batch_progress')][-1]
                    self.assertEqual((batch['waiting'], batch['failed']), (len(names) - int(fatal), int(fatal)))
                    if not fatal:
                        self.assertNotIn('失败/中止', batch['message'])
                    self.assertTrue(all(r['error']['code'] in ({'TASK_FAILED', 'PROVIDER_PENDING'} if fatal else
                                                              {'COLLECTION_FAILED' if collected else 'PROVIDER_PENDING'})
                                        for r in result['design_results' if kind=='image' else 'video_results']))
                    rounds.append((dict(calls), peak, workers))
                    # Resume under a different lease; old ownership cannot write or poll.
                    job['lease'] = db.ident()
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (job['lease'], job['id']))
                    with self.assertRaises(db.LeaseLost):
                        call(evidence, 'provider.poll_existing',
                            lambda: provider.poll_existing(names[0], 'primary', kind, upstream),
                            lambda value: {'result_category':'unexpected_poll','result_count':1})
                    self.assertEqual(dict(calls), rounds[-1][0])
                    os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = job['lease']
                with db.tx() as cur:
                    cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 8', (job['id'],))
                    rows = cur.fetchall()
                self.assertEqual(len(rows), len(names))
                self.assertEqual({row['task_id'] for row in rows}, {'original-' + name for name in names})
                self.assertEqual({row['state'] for row in rows}, {'failed', 'accepted'} if fatal else {'completed' if collected else 'accepted'})
                self.assertEqual(submissions, Counter() if preaccepted else Counter({name: 1 for name in names}))
                self.assertEqual(executor.load_run_state('isolated-batch')['credits_spent'], 0)
                if evidence:
                    def route():
                        self.assertEqual([row['name'] for row in evidence.calls],
                                         ['generation.batch','provider.poll_existing'] * len(worker_counts))
                        for actual, maximum, workers in rounds:
                            self.assertEqual(actual, {'original-'+name:1 for name in names})
                            self.assertLessEqual(maximum, workers)
                        return {'matched_count':sum(sum(actual.values()) for actual,_,_ in rounds),
                                'expected_count':len(names)*len(worker_counts)}
                    def no_duplicates():
                        self.assertEqual(submissions, Counter() if preaccepted else Counter(dict.fromkeys(names,1)))
                        self.assertEqual(len(rows), len(names))
                        return {'submit_count':sum(submissions.values()),'resource_count':len(rows)}
                    def identity():
                        with db.tx() as cur:
                            cur.execute('SELECT request_key,task_id,conversation_id,state FROM provider_attempts WHERE job_id=%s LIMIT 8', (job['id'],))
                            actual = cur.fetchall()
                        self.assertEqual({row['request_key'] for row in actual},
                            {provider.request_key(job['id'],kind,name,'primary') for name in names})
                        self.assertEqual({row['task_id'] for row in actual}, {'original-'+name for name in names})
                        for row in actual:
                            expected = 'completed' if collected else 'accepted'
                            if fatal and row['task_id'] == 'original-' + sorted(names)[0]:
                                expected = 'failed'
                            self.assertEqual((row['conversation_id'],row['state']), (job['conversation_id'],expected))
                        return {'matched_count':len(actual),'expected_count':len(names)}
                    evidence.assertion('dedicated_tools_first', route)
                    evidence.assertion('no_duplicate_side_effects', no_duplicates)
                    evidence.assertion('original_identity_preserved', identity)


    @batch_evidence()
    def test_pending_receipts_do_not_starve_later_shots_after_takeover(self):
        self.exercise_pending()

    @batch_evidence()
    def test_collection_retry_keeps_all_original_receipts_without_new_submissions(self):
        self.exercise_pending(collected=True)

    @batch_evidence()
    def test_cancelled_job_still_reconciles_every_accepted_shot(self):
        self.exercise_pending(cancelled=True)

    @batch_evidence()
    def test_approved_batch_starts_all_items_once_with_bounded_concurrency(self):
        self.exercise_pending(preaccepted=False)


    @batch_evidence()
    def test_pending_images_do_not_starve_siblings_after_takeover(self):
        self.exercise_pending(kind='image')

    @batch_evidence()
    def test_image_collection_retries_original_receipts_without_resubmission(self):
        self.exercise_pending(kind='image', collected=True)

    @batch_evidence()
    def test_cancelled_image_job_reconciles_all_accepted_siblings(self):
        self.exercise_pending(kind='image', cancelled=True)

    @batch_evidence()
    def test_cancelled_image_dag_still_reconciles_previously_accepted_children(self):
        self.exercise_pending(kind='image', cancelled=True, dependent=True)

    @batch_evidence()
    def test_cancelled_image_takeover_recovers_originals_without_local_references(self):
        self.exercise_pending(kind='image', cancelled=True, dependent=True, missing_refs=True)

    @batch_evidence()
    def test_cancelled_video_takeover_recovers_originals_without_local_references(self):
        self.exercise_pending(cancelled=True, missing_refs=True)

    @batch_evidence()
    def test_independent_images_submit_once_with_bounded_parallelism(self):
        self.exercise_pending(kind='image', preaccepted=False)

    @batch_evidence(jobs=2)
    def test_fatal_original_image_still_drains_accepted_siblings_outside_current_wave(self):
        for workers in (1, 2):
            self.exercise_pending(kind='image', fatal=True, worker_counts=(workers,))

    @batch_evidence(jobs=2)
    def test_fatal_original_video_still_drains_accepted_siblings_outside_current_wave(self):
        for workers in (1, 2):
            self.exercise_pending(fatal=True, worker_counts=(workers,))


if __name__ == '__main__':
    unittest.main(verbosity=2)
