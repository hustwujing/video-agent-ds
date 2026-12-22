"""Real SQL ledger, file locks and threads; controlled provider/download fault hooks."""
from collections import Counter
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from shared import db, generation_scope, media, media_queue, provider
from shared.objects import ObjectStore
from shared.generation_scope import dependencies
import check_provider_deletion as fixtures
from generation_fixtures import authorize
from v6_scope_dependency_hooks import dependency_evidence
from test_v4_image_search import png


from v6_research_hooks import OwnedRedis


class ImageDependencies(OwnedRedis, unittest.TestCase):
    setUp = fixtures.ProviderDeletion.setUp
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def exercise(self, *, failed=False, crash=False, external=False, explicit=False, repair=False, refill=False, resume=False, self_edit=False):
        job, _ = self.fixture(state=None, running=True)
        names = ['parent', 'child', 'sibling']
        items = [{'design_id': name, 'status': 'pending', 'prompt': name, 'ref_images': [],
                  'adapter_routes': {'primary': {'model': 'seedream-5.0-pro', 'params': {}}}} for name in names]
        if explicit:
            items[1]['depends_on_design_ids'] = ['parent']
        else:
            items[1]['ref_images'] = [{'stage_ref': 'design:parent'}]
        if repair:
            items[0].update(status='completed', result_url='https://example.invalid/old.png',
                            takes=[{'task_id':'old-parent','version':1,'result_url':'https://example.invalid/old.png'}])
            items[1]['ref_images'][0]['uploaded_url']='https://example.invalid/old.png'
        state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                 'run_id': 'dependency-run', 'plan_version': 1, 'phase': 'PLAN', 'resolution': '720p',
                 'aspect_ratio': '16:9', 'credits_spent': 0, 'updream_project_id': 'owned',
                 'design_image_stage': items, 'video_shots': [], 'summary': {}, 'budget': {}}
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']))
        if self_edit:
            with patch.object(orchestrator, 'RUNS_ROOT', Path(folder)):
                path = orchestrator.run_dir_of('dependency-run')/'generated'/'parent_v1.png'
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(png(43))
                items[0].update(active_take_index=0,local_path=str(path))
                items[0]['takes'][0].update(take_id='parent_v1',media_job_id='prior-job',local_path=str(path))
                orchestrator.save_run_state(state)
                state = orchestrator.patch_run_stage('dependency-run','qc_repair', {
                    'design_id':'parent','issue':'调整光线','source_refs':['design:parent'],'prompt':'晨光照明'})
                self.assertEqual(dependencies(state['design_image_stage'][0]),[])
        targets = ['child'] if external else names
        with db.tx() as cur:
            frozen = authorize(cur, job['id'], targets, domain='image', phase='repair' if repair else 'design', state=state)
            self.assertEqual(frozen['generation_settings']['model'], 'seedream-5.0-pro')
            if resume:
                cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6) WHERE id=%s',(job['id'],))
                cur.execute('SELECT * FROM media_jobs WHERE id=%s',(job['id'],))
                media_queue.enqueue(cur,cur.fetchone())
        cycle = 0
        polls = Counter()
        barrier = Barrier(2, timeout=8)
        child_started = Event()
        seen = Counter(); lock = Lock(); context = ContextVar('owned_material_marker'); context.set('owned')

        def upstream(command):
            self.assertEqual(context.get(), 'owned', 'thread lost its material/diagnostic context')
            if 'generate' in command:
                key = command[command.index('--idempotency-key') + 1]
                name = next(n for n in names if provider.request_key(job['id'], 'image', n, 'primary') == key)
                with lock:seen[name] += 1
                if name != 'child':
                    barrier.wait()
                    if self_edit and name == 'parent':
                        params = json.loads(Path(command[command.index('--params-json') + 1]).read_text())
                        self.assertIn('https://example.invalid/old.png',str(params))
                    if refill and name == 'sibling':
                        self.assertTrue(child_started.wait(5), 'child waited for unrelated sibling')
                else:
                    if resume:
                        self.assertEqual(cycle, 2)
                    child_started.set()
                    snapshot = orchestrator.load_run_state('dependency-run')
                    self.assertEqual(snapshot['design_image_stage'][0]['status'], 'completed')
                    if not explicit:
                        params = json.loads(Path(command[command.index('--params-json') + 1]).read_text())
                        self.assertIn('https://example.invalid/parent.png', str(params))
                        self.assertNotIn('https://example.invalid/old.png',str(params))
                if name == 'parent' and crash:raise ConnectionResetError('owned loss before acknowledgement')
                if name == 'parent' and failed:
                    return {'ok': False, 'error': {'code': 'CONTENT_POLICY', 'message': 'owned rejection'}}
                return {'ok': True, 'data': {'task_id': name, 'status': 'running'}}
            name = command[-1]
            if resume:
                with lock:polls[name] += 1
                if cycle == 1 or (cycle == 2 and name == 'sibling'):
                    return {'ok':True,'data':{'task_id':name,'status':'running'}}
            return {'ok': True, 'data': {'task_id': name, 'status': 'succeeded',
                                       'result_url': f'https://example.invalid/{name}.png'}}

        def download(url, path):
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(png(42)); return path

        with patch.object(orchestrator, 'RUNS_ROOT', Path(folder)), \
                patch.object(executor, 'preprocess_run_media', return_value={}), \
                patch.object(executor, 'default_updream_runner', upstream), \
                patch.object(executor, '_download_url', side_effect=download), \
                patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}):
            orchestrator.save_run_state(state)
            phase='repair' if repair else 'design'
            # DS stages image-domain compiler consent as design even for a
            # repair job; the exact repair phase remains in the SQL scope.
            if resume:
                with patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':''}):
                    store = ObjectStore()
                store.local = Path(folder)/'objects'
                leases = set()
                for cycle in (1,2,3):
                    claimed = media.claim('image_generation', admission=False)
                    self.assertEqual(claimed['id'],job['id'])
                    self.assertNotIn(claimed['lease'],leases)
                    leases.add(claimed['lease'])
                    job.update(lease=claimed['lease'])
                    os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = job['lease']
                    workspace = Path(folder)/str(cycle)
                    workspace.mkdir()
                    manifest = db.decode(claimed['draft_workspace']) or {}
                    orchestrator.RUNS_ROOT = workspace/'runs'
                    if cycle == 1:
                        orchestrator.save_run_state(state)
                    else:
                        store.hydrate(manifest,workspace,portable=True)
                    generation_scope.stage_execution(claimed,workspace,manifest)
                    self.assertFalse(claimed.get('recovery_only'))
                    result = executor.run_generation('dependency-run', phase, targets, runner=upstream, max_concurrency=2)
                    self.assertEqual(result['ok'], cycle == 3, result.get('error'))
                    if cycle < 3:
                        self.assertEqual(seen,Counter(dict.fromkeys(names if cycle == 2 else ['parent','sibling'],1)))
                        self.assertTrue(provider.pending_attempts(claimed).get('accepted'))
                        generation_scope.clear_execution(workspace,claimed['run_id'])
                        manifest = store.snapshot(workspace,portable=True,previous=manifest)
                        media.pause(claimed,0,'await_provider',manifest)
                        with db.tx() as cur:
                            cur.execute('SELECT lease,phase FROM media_jobs WHERE id=%s',(job['id'],))
                            self.assertEqual(cur.fetchone(),{'lease':None,'phase':'await_provider'})
                self.assertEqual(polls,Counter(parent=2,sibling=3,child=1))
            else:
                orchestrator.authorize_run_generation('dependency-run', 'design', targets)
                result = executor.run_generation('dependency-run', phase, targets, runner=upstream, max_concurrency=2)
            current = orchestrator.load_run_state('dependency-run')
            by_id = {d['design_id']: d for d in current['design_image_stage']}
            if external:
                self.assertFalse(result['ok']);self.assertFalse(seen)
                self.assertEqual(result['error']['code'], 'DESIGN_DEPENDENCY_NOT_READY')
                self.dependency_process_facts = {
                    'submissions': dict(seen), 'child_status': by_id['child']['status'],
                    'parent_take_ids': [t['task_id'] for t in by_id['parent'].get('takes', [])],
                    'sibling_take_ids': [t['task_id'] for t in by_id['sibling'].get('takes', [])],
                }
                return
            self.assertEqual(seen, Counter({'parent': 1, 'sibling': 1} if failed or crash else dict.fromkeys(names, 1)))
            self.assertEqual(result['ok'], not (failed or crash))
            self.assertEqual(by_id['sibling']['status'], 'completed')
            self.assertEqual(len(by_id['sibling']['takes']), 1)
            self.assertTrue(Path(by_id['sibling']['local_path']).is_file())
            if failed or crash:
                self.assertEqual(by_id['child']['status'], 'pending')
            else:
                self.assertTrue(all(len(d['takes']) == (2 if repair and key=='parent' else 1) for key,d in by_id.items()))
                if repair:self.assertEqual(by_id['parent']['takes'][0]['task_id'],'old-parent')
                if self_edit:
                    ref, = by_id['parent']['ref_images']
                    self.assertEqual(ref['source_take']['task_id'],'old-parent')
                    self.assertEqual(ref['uploaded_url'],'https://example.invalid/old.png')
                repeated = executor.run_generation('dependency-run', 'design', targets, runner=upstream)
                self.assertTrue(repeated['ok']);self.assertEqual(repeated['design_results'], [])
                self.assertEqual(seen, Counter(dict.fromkeys(names, 1)))
                self.assertEqual(orchestrator.load_run_state('dependency-run')['credits_spent'], current['credits_spent'])
            with db.tx() as cur:
                cur.execute('SELECT item_id,state,task_id FROM provider_attempts WHERE job_id=%s LIMIT 4', (job['id'],))
                rows = {r['item_id']: r for r in cur.fetchall()}
            self.assertEqual(rows['sibling']['state'], 'completed')
            if crash:
                # Abrupt execution before remember() keeps the original submitting reservation.
                self.assertEqual(rows['parent']['state'], 'submitting')
                again = executor.run_generation('dependency-run', 'design', targets, runner=upstream)
                self.assertFalse(again['ok'])
                self.assertEqual(seen, Counter({'parent': 1, 'sibling': 1}))
            self.assertEqual(set(rows), set(seen))
            self.dependency_process_facts = {
                'submissions': dict(seen), 'child_status': by_id['child']['status'],
                'parent_take_ids': [take['task_id'] for take in by_id['parent'].get('takes', [])],
                'sibling_take_ids': [take['task_id'] for take in by_id['sibling'].get('takes', [])],
            }

    def test_terminal_error_survives_pause_and_reclaim_with_slow_failed_sibling(self):
        import importlib.util
        from scripts.real_machine_hooks import DirectToolEvidence
        from shared import objects
        root = Path(__file__).resolve().parents[1]
        self.enterContext(patch.object(sys, 'path', [str(root/'edit-worker'), *sys.path]))
        spec = importlib.util.spec_from_file_location('dependency_worker', root/'edit-worker/main.py')
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        owned, _ = self.fixture(state=None, running=True)
        jid = owned['id']
        names = ['broken','pending','unstarted']
        state = {'schema_version':'video_agent.run_state/v6', 'shooting_ruleset':orchestrator.SHOOTING_RULESET,
                 'run_id':'interrupted-run','plan_version':1,'phase':'PLAN','resolution':'720p',
                 'aspect_ratio':'16:9','credits_spent':0,'updream_project_id':'owned','video_shots':[],
                 'design_image_stage':[{'design_id':name,'status':'pending','prompt':name,'ref_images':[],
                      'adapter_routes':{'primary':{'model':'seedream-5.0-pro','params':{}}}} for name in names],
                 'summary':{},'budget':{}}
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])))
        self.enterContext(patch.dict(os.environ, XIAOBAI_S3_BUCKET='', XIAOBAI_BOS_BUCKET=''))
        self.enterContext(patch.object(worker, 'DATA', folder))
        self.enterContext(patch.object(objects, 'DATA', folder))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', folder/'initial'/'runs'))
        (folder/'tmp').mkdir()
        with db.tx() as cur:
            authorize(cur,jid,names,domain='image',phase='design',state=state)
            for name, status in [('broken','failed'),('pending','accepted')]:
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,"
                            "state,task_id,error_code,project_id) VALUES(%s,%s,'image',%s,%s,%s,%s,%s,'owned')",
                            (jid,provider.request_key(jid,'image',name,'primary'),name,owned['conversation_id'],
                             status,name,'TASK_FAILED' if status=='failed' else None))
        orchestrator.save_run_state(state)
        manifest = ObjectStore().snapshot(folder/'initial',portable=True)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6),draft_workspace=%s WHERE id=%s',
                        (db.encode(manifest),jid))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(jid,))
            media_queue.enqueue(cur,cur.fetchone())

        started, calls, attempts, phases = Event(), [], [], []
        real_image = executor._execute_single_design_image
        def controlled_image(*args, **kwargs):
            # The original failure can be read later than another sibling's pending result.
            if len(attempts) == 2 and args[2]['design_id'] == 'broken':
                started.wait(3)
            return real_image(*args, **kwargs)
        def upstream(command):
            if 'generate' in command:
                calls.append('new_submit')
                started.set()
                return {'ok':True,'data':{'task_id':'unstarted','status':'running'}}
            calls.append(command[-1])
            return {'ok':True,'data':{'task_id':command[-1],'status':'running'}}
        def cli(command, workspace, *, job, **kw):
            self.assertEqual(command[0],'run-generation')
            attempts.append(job.get('recovery_only',False))
            with patch.object(orchestrator,'RUNS_ROOT',workspace/'runs'), patch.dict(os.environ,
                    XIAOBAI_MEDIA_JOB_ID=jid, XIAOBAI_MEDIA_JOB_LEASE=job['lease'],
                    XIAOBAI_MEDIA_RECOVERY_ONLY='1' if attempts[-1] else ''):
                return executor.run_generation(state['run_id'],'design',names,runner=upstream,max_concurrency=len(attempts))
        self.enterContext(patch.object(executor,'_execute_single_design_image',controlled_image))
        self.enterContext(patch.object(executor,'default_updream_runner',upstream))
        self.enterContext(patch.object(executor,'preprocess_run_media',return_value={}))
        self.enterContext(patch.object(worker,'run_cli',cli))
        configured = worker.configured
        self.enterContext(patch.object(worker,'configured',
            lambda key:0 if key == 'GENERATION_POLL_SECONDS' else configured(key)))
        identity = {'conversation_id':owned['conversation_id'],'job_id':jid,'turn_id':owned['turn_id']}
        with DirectToolEvidence(self._testMethodName,identity) as evidence:
            leases = set()
            for _ in range(2):
                job = evidence.call('media.claim',lambda:media.claim('image_generation',admission=False),
                    lambda row:{'result_category':'original_claimed','matched_count':int(row['id']==jid)})
                self.assertEqual(job['id'],jid)
                self.assertNotIn(job['lease'],leases)
                leases.add(job['lease'])
                def execute():
                    worker.execute_pinned_job(job)
                    with db.tx() as cur:
                        cur.execute('SELECT phase,lease FROM media_jobs WHERE id=%s',(jid,))
                        row = cur.fetchone()
                        self.assertIsNone(row['lease'])
                        phases.append(row['phase'])
                    return row
                evidence.call('media.execute_pinned_job',execute,
                              lambda row:{'result_category':row['phase'],'result_count':len(calls)})
            def route():
                self.assertEqual(calls,['pending','pending'])
                self.assertEqual(phases,['recover_provider','recover_provider'])
                self.assertEqual(attempts,[False,True])
                return {'matched_count':len(attempts)}
            def duplicates():
                with db.tx() as cur:
                    cur.execute('SELECT item_id,task_id,state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 4',(jid,))
                    rows = cur.fetchall()
                self.assertEqual([(r['item_id'],r['task_id'],r['state']) for r in rows],
                                 [('broken','broken','failed'),('pending','pending','accepted')])
                return {'submit_count':calls.count('new_submit'),'result_count':len(rows)}
            def original():
                self.assertEqual(len(leases),2)
                with db.tx() as cur:
                    with self.assertRaises(db.LeaseLost):
                        media.owned(cur,job)
                return {'matched_count':len(leases)}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('no_duplicate_side_effects',duplicates)
            evidence.assertion('original_identity_preserved',original)

    @dependency_evidence(attempts=3, executions=2, parent_state='completed')
    def test_siblings_overlap_and_dependent_uses_committed_parent(self):self.exercise()

    @dependency_evidence(attempts=3, executions=2, parent_state='completed', repair=True)
    def test_self_repair_uses_previous_take_but_child_requires_new_take(self):
        self.exercise(repair=True, self_edit=True)

    @dependency_evidence(attempts=3, executions=4, resume=True, parent_state='completed')
    def test_media_reclaim_runs_child_while_sibling_remains_pending(self):
        self.exercise(resume=True)

    @dependency_evidence(attempts=3, executions=4, resume=True, parent_state='completed', repair=True)
    def test_media_reclaim_uses_only_new_repair_take_while_sibling_remains_pending(self):
        self.exercise(repair=True, resume=True)

    @dependency_evidence(attempts=3, executions=2, parent_state='completed', repair=True)
    def test_repair_child_starts_after_new_parent_commit_while_unrelated_sibling_waits(self):
        self.exercise(repair=True, refill=True)

    @dependency_evidence(attempts=3, executions=2, parent_state='completed')
    def test_explicit_dependency_orders_execution_without_image_reference(self):self.exercise(explicit=True)
    @dependency_evidence(attempts=2, executions=1, parent_state='rejected')
    def test_failed_parent_keeps_successful_sibling_and_blocks_child(self):self.exercise(failed=True)
    @dependency_evidence(attempts=2, executions=2, parent_state='submitting')
    def test_unknown_parent_keeps_original_ledger_and_blocks_child(self):self.exercise(crash=True)
    @dependency_evidence(attempts=0, executions=1, parent_state=None)
    def test_external_unfinished_dependency_cannot_expand_paid_scope(self):self.exercise(external=True)
    @dependency_evidence(attempts=3, executions=2, parent_state='completed', repair=True)
    def test_repair_waits_for_new_parent_take_and_preserves_old_take(self):self.exercise(repair=True)


    def test_legacy_image_releases_worker_between_original_task_queries(self):
        import importlib.util
        from scripts.real_machine_hooks import DirectToolEvidence
        from shared import objects
        root = Path(__file__).resolve().parents[1]
        self.enterContext(patch.object(sys,'path',[str(root/'edit-worker'),*sys.path]))
        spec = importlib.util.spec_from_file_location('legacy_worker',root/'edit-worker/main.py')
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        owned,_ = self.fixture(state=None,running=True)
        jid = owned['id']
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])))
        (folder/'tmp').mkdir()
        self.enterContext(patch.dict(os.environ,XIAOBAI_S3_BUCKET='',XIAOBAI_BOS_BUCKET=''))
        self.enterContext(patch.object(worker,'DATA',folder))
        self.enterContext(patch.object(objects,'DATA',folder))
        self.enterContext(patch.object(orchestrator,'RUNS_ROOT',folder/'initial'/'runs'))
        state = {'schema_version':'video_agent.run_state/v6','shooting_ruleset':orchestrator.SHOOTING_RULESET,
                 'run_id':'legacy-image','plan_version':1,'phase':'PLAN','resolution':'720p','aspect_ratio':'16:9',
                 'credits_spent':0,'updream_project_id':'owned','video_shots':[], 'summary':{},'budget':{},
                 'design_image_stage':[{'design_id':'parent','prompt':'harbour','ref_images':[],'status':'pending',
                     'active_task_id':'legacy-original','active_task_route':'primary','active_task_model':'seedream-5.0-pro',
                     'adapter_routes':{'primary':{'model':'seedream-5.0-pro','params':{}}}}]}
        with db.tx() as cur:
            authorize(cur,jid,['parent'],domain='image',phase='design',state=state)
        orchestrator.save_run_state(state)
        store = ObjectStore()
        manifest = store.snapshot(folder/'initial',portable=True)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6),draft_workspace=%s WHERE id=%s',
                        (db.encode(manifest),jid))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(jid,))
            media_queue.enqueue(cur,cur.fetchone())
        import time
        self.enterContext(patch.dict(os.environ, XIAOBAI_GENERATION_POLL_SECONDS='1'))
        calls, claims, receipts = [], [], []
        def upstream(command):
            calls.append(command)
            data = {'task_id':'legacy-original','status':'running'}
            if len(claims)==2:
                data.update(status='completed',result_url='https://example.invalid/original.png')
            return {'ok':True,'data':data}
        def download(url,path):
            self.assertEqual(url,'https://example.invalid/original.png')
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(png(42))
            return path
        def cli(command,workspace,*,job,**kwargs):
            self.assertEqual(command[0],'run-generation')
            with patch.object(orchestrator,'RUNS_ROOT',workspace/'runs'), patch.dict(os.environ,
                    XIAOBAI_MEDIA_JOB_ID=jid,XIAOBAI_MEDIA_JOB_LEASE=job['lease']):
                result = executor.run_generation(state['run_id'],'design',['parent'],runner=upstream,max_concurrency=1)
                receipts.append(orchestrator.load_run_state(state['run_id'])['design_image_stage'][0])
                return result
        self.enterContext(patch.object(worker,'run_cli',cli))
        self.enterContext(patch.object(executor,'default_updream_runner',upstream))
        self.enterContext(patch.object(executor,'preprocess_run_media',return_value={}))
        self.enterContext(patch.object(executor,'_download_url',side_effect=download))
        identity = {'conversation_id':owned['conversation_id'],'job_id':jid,'turn_id':owned['turn_id']}
        with DirectToolEvidence(self._testMethodName,identity) as evidence:
            for index in range(2):
                claim = evidence.call('media.claim',lambda:media.claim('image_generation',admission=False),
                    lambda row:{'result_category':'original_claimed','matched_count':int(row['id']==jid)})
                self.assertEqual(claim['id'],jid)
                claims.append(claim)
                def run():
                    worker.execute_pinned_job(claim)
                    with db.tx() as cur:
                        cur.execute('SELECT phase,status,lease,next_at FROM media_jobs WHERE id=%s',(jid,))
                        return cur.fetchone()
                row = evidence.call('media.execute_pinned_job',run,
                    lambda row:{'result_category':row['phase'],'result_count':len(calls)})
                self.assertEqual([command[-3:] for command in calls],[['task','get','legacy-original']]*(index+1))
                self.assertIsNone(row['lease'])
                if not index:
                    self.assertEqual((row['phase'],row['status']),('await_provider','running'))
                    self.assertEqual(receipts[0]['active_task_id'],'legacy-original')
                    self.assertFalse(receipts[0].get('attempts'))
                    time.sleep(1.05)
                else:
                    self.assertEqual(row['status'],'completed')
            def route():
                self.assertEqual([call['name'] for call in evidence.calls],['media.claim','media.execute_pinned_job']*2)
                self.assertEqual(len(calls),2)
                return {'matched_count':len(calls)}
            def original():
                self.assertNotEqual(claims[0]['lease'],claims[1]['lease'])
                self.assertEqual(claims[0]['processing_started_at'],claims[1]['processing_started_at'])
                self.assertNotIn('active_task_id',receipts[-1])
                self.assertEqual([take['task_id'] for take in receipts[-1]['takes']],['legacy-original'])
                return {'matched_count':len(claims)}
            def duplicates():
                self.assertFalse(any('generate' in cmd or 'wait' in cmd for cmd in calls))
                with db.tx() as cur:
                    cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 1',(jid,))
                    self.assertIsNone(cur.fetchone())
                return {'submit_count':0}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('original_identity_preserved',original)
            evidence.assertion('no_duplicate_side_effects',duplicates)


if __name__ == '__main__':unittest.main(verbosity=2)
