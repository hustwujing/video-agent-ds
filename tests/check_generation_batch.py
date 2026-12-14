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


class GenerationBatch(unittest.TestCase):
    setUp = check_provider_deletion.ProviderDeletion.setUp
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def exercise_unresolved(self,kind,capacity=False):
        job,_=self.fixture(state=None,running=True)
        from generation_fixtures import authorize
        with db.tx() as cur:authorize(cur,job['id'],['one'],domain=kind,phase='design' if kind=='image' else 'smoke')
        if capacity:self.fixture(state='unknown')
        calls=[]
        def upstream(command):
            calls.append(command)
            return {'ok':False,'error':{'code':'UPSTREAM_ERROR','message':'temporary upstream failure'}}
        item={'prompt':'A quiet landscape','ref_images':[],
              'adapter_routes':{tier:{'model':'fixture','params':{}} for tier in ('primary','fallback_1','fallback_2')}}
        if kind=='video':item.update(shot_id='one',duration_sec=4,shot_state='generate')
        else:item['design_id']='one'
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
                patch.object(orchestrator,'RUNS_ROOT',Path(folder)), \
                patch.object(executor,'default_updream_runner',upstream), \
                patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease'],
                                       'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'1' if capacity else '30'}):
            state={'schema_version':'video_agent.run_state/v2','shooting_ruleset':orchestrator.SHOOTING_RULESET,
                   'run_id':'isolated-unresolved','video_shots':[item] if kind=='video' else [],
                   'design_image_stage':[item] if kind=='image' else []}
            executor.save_run_state(state)
            # Even an adapter policy permitting retries/fallback cannot override the ledger.
            policy={'error_handling_policy':{'switch_fallback_new_key':['SUBMISSION_UNKNOWN','PROVIDER_CAPACITY']}}
            for _ in range(2):
                if kind=='video':
                    result=executor._execute_single_video_shot('isolated-unresolved',Path(folder),item,policy,'isolated',False,upstream)
                else:
                    result=executor._execute_single_design_image('isolated-unresolved',Path(folder),item,'16:9',policy,'isolated',False,upstream)
                self.assertEqual(result['status'],'halted')
                self.assertEqual(result['error']['code'],'PROVIDER_CAPACITY' if capacity else 'SUBMISSION_UNKNOWN')
                self.assertEqual(len(result['attempts']),1)
                self.assertEqual(result['attempts'][0]['route'],'primary')
            self.assertEqual(len(calls),0 if capacity else 1)
            with db.tx() as cur:
                cur.execute('SELECT state,task_id FROM provider_attempts WHERE job_id=%s LIMIT 4',(job['id'],));rows=list(cur.fetchall())
            self.assertEqual(rows,[] if capacity else [{'state':'unknown','task_id':None}])

    def test_unknown_video_submission_never_switches_route_or_resubmits(self):
        self.exercise_unresolved('video')

    def test_unknown_image_submission_never_switches_route_or_resubmits(self):
        self.exercise_unresolved('image')

    def test_full_provider_budget_never_switches_video_or_image_route(self):
        self.exercise_unresolved('video',capacity=True)
        self.exercise_unresolved('image',capacity=True)

    def exercise_pending(self, *, collected=False, cancelled=False, preaccepted=True):
        names = ('harbor', 'garden', 'snowfield', 'station', 'orchard', 'island', 'forest')
        job, _ = self.fixture(state=None, running=True)
        with db.tx() as cur:
            from generation_fixtures import authorize
            authorize(cur,job['id'],list(names))
            for name in names if preaccepted else ():
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id) "
                            "VALUES(%s,%s,'video',%s,%s,%s,%s)",
                            (job['id'], provider.request_key(job['id'], 'video', name, 'primary'),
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
                name = next(name for name in names if provider.request_key(job['id'], 'video', name, 'primary') == key)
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
                return {'ok': True, 'data': {'task_id': cmd[-1], 'status': 'running'}}
            finally:
                with lock:
                    active -= 1

        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
                patch.object(orchestrator, 'RUNS_ROOT', Path(folder)), \
                patch.object(executor, 'default_updream_runner', upstream), \
                patch.object(executor, 'preprocess_run_media', return_value={}):
            state = {'schema_version': 'video_agent.run_state/v2', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'isolated-batch', 'phase': 'PLAN', 'resolution': '720p', 'aspect_ratio': '16:9',
                     'updream_project_id': 'isolated', 'credits_spent': 0, 'design_image_stage': [],
                     'video_shots': [{'shot_id': name, 'shot_state': 'generate', 'duration_sec': 4,
                                     'status': 'pending', 'prompt': 'A quiet landscape', 'ref_images': [],
                                     'adapter_routes': {'primary': {'model': 'fixture', 'params': {}}}}
                                    for name in names], 'summary': {}, 'budget': {}}
            executor.save_run_state(state)
            orchestrator.authorize_run_generation('isolated-batch','batch',list(names))
            with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}):
                for workers in (1, 2):
                    calls.clear()
                    peak = 0
                    progress = io.StringIO()
                    with redirect_stderr(progress):
                        result = executor.run_generation('isolated-batch', phase='batch', shot_ids=list(names),
                                                         runner=upstream, max_concurrency=workers)
                    self.assertEqual(calls, Counter({'original-' + name: 1 for name in names}))
                    self.assertLessEqual(peak, workers)
                    self.assertEqual(len(result['video_results']), len(names))
                    self.assertFalse(result['ok'])
                    events = [json.loads(line.removeprefix('[PROGRESS] ')) for line in progress.getvalue().splitlines()
                              if line.startswith('[PROGRESS] ')]
                    batch = [event for event in events if event['stage'] == 'batch_progress'][-1]
                    self.assertEqual((batch['waiting'], batch['failed']), (len(names), 0))
                    self.assertNotIn('失败/中止', batch['message'])
                    self.assertTrue(all(r['error']['code'] == ('COLLECTION_FAILED' if collected else 'PROVIDER_PENDING')
                                        for r in result['video_results']))
                    # Resume under a different lease; old ownership cannot write or poll.
                    job['lease'] = db.ident()
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (job['lease'], job['id']))
                    with self.assertRaises(db.LeaseLost):
                        provider.poll_existing(names[0], 'primary', 'video', upstream)
                    os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = job['lease']
                with db.tx() as cur:
                    cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 8', (job['id'],))
                    rows = cur.fetchall()
                self.assertEqual(len(rows), len(names))
                self.assertEqual({row['task_id'] for row in rows}, {'original-' + name for name in names})
                self.assertEqual({row['state'] for row in rows}, {'completed' if collected else 'accepted'})
                self.assertEqual(submissions, Counter() if preaccepted else Counter({name: 1 for name in names}))
                self.assertEqual(executor.load_run_state('isolated-batch')['credits_spent'], 0)

    def test_pending_receipts_do_not_starve_later_shots_after_takeover(self):
        self.exercise_pending()

    def test_collection_retry_keeps_all_original_receipts_without_new_submissions(self):
        self.exercise_pending(collected=True)

    def test_cancelled_job_still_reconciles_every_accepted_shot(self):
        self.exercise_pending(cancelled=True)

    def test_approved_batch_starts_all_items_once_with_bounded_concurrency(self):
        self.exercise_pending(preaccepted=False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
