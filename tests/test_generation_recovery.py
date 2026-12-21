"""Fault injection for pre-ledger workspace recovery and artifact publication."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor


class LegacyRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.submit = self.enterContext(patch.object(executor, '_submit_media', side_effect=AssertionError('resubmission')))
        self.clear = self.enterContext(patch.object(executor, '_persist_active_task_locked',
                                                  side_effect=AssertionError('early receipt deletion')))

    def recover(self, replies, video=False, repair=False):
        self.commands = commands = []
        def upstream(command):
            self.assertIn(command[2], ('get', 'wait'))
            self.assertEqual(command[3], 'original')
            commands.append(command)
            return replies[min(len(commands), len(replies)) - 1]
        item = {'active_task_id': 'original', 'model_used': 'later-version', 'prompt': 'edited'}
        if video:
            result = executor._execute_single_video_shot('film', self.root, dict(item, shot_id='one'),
                                                       {}, None, False, upstream, is_repair=repair)
        else:
            result = executor._execute_single_design_image('film', self.root, dict(item, design_id='one'),
                                                         '1:1', {}, None, False, upstream, is_repair=repair)
        self.assertEqual(result['task_id'], 'original')
        self.assertGreater(len(commands), 0)
        self.submit.assert_not_called()
        self.clear.assert_not_called()
        return result

    def test_uncertain_receipts_do_not_reopen_generation_even_on_repair(self):
        running = {'ok':True,'data':{'status':'running'}}
        mismatch = {'ok':True,'data':{'task_id':'original','task':{'id':'other','status':'completed',
                                                               'result_url':'https://other.invalid/asset'}}}
        for replies in ([{'ok':False,'error':{'code':'404'}}], [{'ok':True,'data':{'status':'completed'}}],
                        [mismatch], [running,mismatch], [running,{'ok':False,'error':{'code':'TASK_TIMEOUT'}}],
                        [running,{'ok':False,'error':{'code':'NOT_FOUND'}}]):
            for video in (False,True):
                for repair in (False,True):
                    with self.subTest(video=video,repair=repair,reply=replies[-1]):
                        result = self.recover(replies, video, repair)
                        self.assertEqual(result['status'], 'halted')
                        self.assertTrue(result['timeout_pending'])

    @patch.dict('os.environ', XIAOBAI_MEDIA_JOB_ID='job')
    def test_worker_queries_once_and_only_authorizes_known_original(self):
        for video in (False, True):
            for status, task_id, resume in [('running','original',True),('processing','original',True),
                                            ('queued','other',False),('undefined','original',False)]:
                data = {'task':{'id':task_id,'status':status}}
                result = self.recover([{'ok':True,'data':data}],video,repair=True)
                self.assertEqual(self.commands,[['updream','task','get','original']])
                self.assertEqual(result.get('legacy_task_wait',False),resume)
                if resume:
                    self.assertEqual(result['attempts'],[])

    @patch.dict('os.environ', XIAOBAI_MEDIA_JOB_ID='job')
    def test_worker_limits_read_only_query_and_prevents_fallback_wait(self):
        from shared.runtime_config import value
        with patch.object(executor.subprocess,'run',side_effect=executor.subprocess.TimeoutExpired('task',1)) as run:
            reply = executor.default_updream_runner(['updream','--project','a','task','get','original'])
            self.assertEqual(reply['error']['code'],'TASK_TIMEOUT')
            self.assertEqual(run.call_args.kwargs['timeout'],value('EXTERNAL_RECONCILE_REQUEST_SECONDS'))
            status, _ = executor._continue_waiting_task('original','video','id','model','tier',None,
                                                       executor.default_updream_runner)
            self.assertEqual(status,'halted')
            run.assert_called_once()

    def test_original_status_and_failure_cause_survive_recovery(self):
        from shared.errors import generation_error
        for video in (False,True):
            for status,code,expected in [
                    ('cancelled',None,'provider_task_cancelled'),
                    ('failed','SERVICE_UNAVAILABLE','provider_task_failed'),
                    ('failed','INTERNAL_ERROR','provider_task_internal_error')]:
                task=dict(id='original',status=status,error_code=code)
                result=self.recover([dict(ok=True,data=dict(task=task))],video,repair=True)
                error=result['error']
                failure=generation_error(error)
                self.assertEqual((failure.code,failure.retryable,failure.side_effect_state),(expected,False,'accepted'))
                self.assertEqual(error['message'],failure.message)
                if code:
                    self.assertIn(code,failure.message)
                self.assertEqual(self.commands,[['updream','task','get','original']])

    def test_terminal_failure_ends_invocation(self):
        for status in ('cancelled', 'failed'):
            result = self.recover([{'ok':True, 'data':{'status':status}}], repair=True)
            self.assertEqual(result['status'], 'failed')
            self.assertTrue(result['original_terminal'])

    def test_success_keeps_identity_until_merge_and_never_invents_original_model(self):
        with patch.object(executor, '_download_url', return_value=self.root/'one.png'):
            result = self.recover([{'ok':True,'data':{'status':'completed','result_url':'https://owned.invalid/a'}}])
        self.assertIsNone(result['model'])
        self.assertEqual(result['input_history_status'], 'unavailable')
        self.assertNotIn('prompt', result)
        self.assertEqual(result['status'], 'completed')



class ArtifactDownload(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.root / 'one.mp4'
        self.dest.write_bytes(b'old')

    @patch.dict('os.environ', XIAOBAI_MEDIA_JOB_ID='collection-test')
    def test_timeout_and_recollection_use_only_original_task(self):
        import os
        import subprocess
        from generation_download_fixture import artifact
        from shared import provider, transfers
        from shared.errors import media_failure
        movie = self.root / 'sample.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=red:s=48x48:d=1',
                        '-c:v','mpeg4',str(movie)],check=True,timeout=8)
        for kind, key, group in [('image','design_id','design_results'),('video','shot_id','video_results')]:
            task = 'receipt-' + kind
            row = dict(state='completed', task_id=task, receipt={},
                       request_key=provider.request_key('collection-test',kind,'garden','primary'))
            item = {key:'garden'}
            def recover(url):
                reply = dict(ok=True,data=dict(task_id=task,result_url=url,status='completed'))
                def runner(command):
                    self.fail('unexpected upstream command')
                with patch.object(provider,'submit_and_wait',return_value=reply) as existing:
                    result = executor._recover_original_generation(self.root,item,kind,[row],runner)
                    existing.assert_called_once()
                    self.assertTrue(existing.call_args.kwargs['existing_only'])
                self.assertEqual(result['task_id'],task)
                return result
            with self.subTest(kind=kind), artifact(b'x'*100,mode='slow') as url, \
                    patch.object(transfers,'TRANSFER_SECONDS',.15):
                failed = recover(url)
                self.assertEqual(failed['status'],'download_failed')
                self.assertNotIn('fixture-private',str(failed))
                value = {'ok':False,group:[failed]}
                if kind == 'image':
                    value['error'] = failed['error']
                failure = media_failure(value, 'run_generation')
                self.assertEqual((failure.code,failure.phase,failure.side_effect_state),
                                 ('artifact_collection_failed','collection','completed'))
                self.assertIn('下载超时',failure.message)
                item['attempts'] = failed['attempts']
            content = movie.read_bytes() if kind == 'video' else b'complete-image'
            with artifact(content) as url:
                with patch.dict(os.environ,XIAOBAI_MEDIA_COLLECTION_EXHAUSTED='1'):
                    with artifact(b'short',mode='short') as broken:
                        last = recover(broken)
                    self.assertTrue(last['error']['data']['last_download_failed'])
                    item['attempts'].extend(last['attempts'])
                    capped = recover(url)
                    self.assertEqual(capped['status'],'download_failed')
                    self.assertEqual(capped['attempts'],[])
                    item['attempts'].pop()
                    complete = recover(url)
                self.assertEqual(complete['status'],'completed')
                self.assertEqual(Path(complete['local_path']).read_bytes(),content)
                self.assertEqual(complete['version'],1)

    def test_untrusted_scheme_denied(self):
        with self.assertRaises(RuntimeError):
            executor._download_url(self.dest.as_uri(), self.dest)
        self.assertEqual(self.dest.read_bytes(), b'old')

    def test_invalid_download_child_emits_safe_event_at_info(self):
        import json
        import os
        import subprocess
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, XIAOBAI_SERVICE='edit-cli', XIAOBAI_LOG_LEVEL='INFO',
                   PYTHONPATH=str(root) + os.pathsep + str(root / 'experiments/video-agent'))
        child = """
from pathlib import Path
from core import executor
try:
    executor._download_url('http://fixture.invalid/private?token=SECRET', Path('test.png'))
except executor.ArtifactDownloadError:
    pass
else:
    raise AssertionError('insecure transfer unexpectedly accepted')
"""
        result = subprocess.run([sys.executable, '-c', child], cwd=self.root, env=env,
                                timeout=15, check=True, capture_output=True, text=True)
        rows = [json.loads(line) for line in result.stderr.splitlines() if line.startswith('{')]
        event, = [row for row in rows if row.get('event') == 'generation.download_failed']
        self.assertEqual(event['service'], 'edit-cli')
        self.assertEqual(event['error_code'], 'invalid_transfer_url')
        self.assertEqual(event['received_bytes'], 0)
        self.assertNotIn('SECRET', result.stderr)
        self.assertEqual(list(self.root.iterdir()), [self.dest])

    def test_download_completed_reports_rate_and_only_public_peers(self):
        import json
        from generation_download_fixture import artifact
        from shared import business, telemetry, transfers
        with artifact(b'new') as url, patch.object(telemetry, 'event') as event:
            executor._download_url(url, self.dest)
            name, = event.call_args.args
            self.assertEqual(name, 'generation.download_completed')
            entry = dict(event.call_args.kwargs, event=name, service='edit-cli')
            self.assertNotIn('peer_ip', entry)
            self.assertNotIn('fixture-private', str(entry))
            self.assertEqual(entry['bytes_per_second'], 3000 // entry['duration_ms'])
            timings = [entry[key] for key in ('resolve_ms', 'sent_ms', 'headers_ms', 'first_byte_ms')]
            self.assertEqual(timings, sorted(timings))
            self.assertEqual(entry['expected_bytes'], entry['received_bytes'])
            for ip in ('127.0.0.1', '10.1.1.2', 'fe80::1%private', 'private.invalid', ['bad'], '8.8.8.8'):
                event.reset_mock()
                row = dict(entry, peer_ip=ip, collection_retries=99, url='PRIVATE')
                business._forward_child_line(json.dumps(row), 'run-generation', {'collection_retries': 2})
                event.assert_called_once()
                fields = event.call_args.kwargs
                self.assertEqual(fields.get('peer_ip'), ip if ip == '8.8.8.8' else None)
                self.assertEqual(fields['collection_retries'], 2)
                self.assertNotIn('PRIVATE', str(fields))
                self.assertNotIn('error_code', fields)
            self.assertIsNone(transfers.public_peer('::1'))

    def test_download_diagnostics_survive_child_boundary_without_urls(self):
        from generation_download_fixture import artifact
        from shared import business, telemetry, transfers
        import json
        for mode, phase in [('headers', 'headers'), ('slow', 'body'), ('short', 'verify')]:
            with self.subTest(mode=mode), artifact(b'x' * 100, mode=mode) as url, \
                    patch.object(transfers, 'TRANSFER_SECONDS', .2), patch.object(telemetry, 'event') as event:
                with self.assertRaises(executor.ArtifactDownloadError):
                    executor._download_url(url, self.dest)
                name, = event.call_args.args
                entry = dict(event.call_args.kwargs, service='edit-cli', event=name)
                self.assertNotIn('fixture-private', str(entry))
                entry.update(url=url, job_id='untrusted', redirects=True, duration_ms=-1)
                event.reset_mock()
                business._forward_child_line(json.dumps(entry), 'run-generation')
                event.assert_called_once()
                fields = event.call_args.kwargs
                self.assertEqual(fields['transport_phase'], phase)
                self.assertNotIn('fixture-private', str(fields))
                self.assertFalse({'job_id', 'duration_ms', 'redirects'} & fields.keys())
                if mode == 'slow':
                    self.assertEqual(fields['http_status'], 200)
                    self.assertEqual(fields['expected_bytes'], 100)
                    self.assertTrue(0 < fields['received_bytes'] < 100)
                if mode == 'headers':
                    self.assertEqual(fields['received_bytes'], 0)
                self.assertEqual(self.dest.read_bytes(), b'old')

    def test_bounded_download_and_atomic_replacement(self):
        import time
        from shared import transfers
        from generation_download_fixture import artifact
        for mode, size, limit in [('short',100,1000),('ok',100,32),('unknown_length',100,32),
                                  ('ok',0,1000),('headers',100,1000),('slow',100,1000)]:
            with self.subTest(mode=mode), artifact(b'x'*size, mode=mode) as url, \
                    patch.object(executor, 'configured', return_value=limit), \
                    patch.object(transfers, 'TRANSFER_SECONDS', .15):
                start = time.monotonic()
                with self.assertRaises(RuntimeError) as error:
                    executor._download_url(url, self.dest)
                self.assertLess(time.monotonic()-start, .8)
                self.assertNotIn('fixture-private', str(error.exception))
                self.assertEqual(self.dest.read_bytes(), b'old')
                self.assertEqual(list(self.root.iterdir()), [self.dest])
        with artifact(b'new') as url:
            self.assertEqual(executor._download_url(url, self.dest), self.dest)
        self.assertEqual(self.dest.read_bytes(), b'new')


class RestartDuringCollection(unittest.TestCase):
    def test_wait_or_download_failure_then_restart_never_submits_twice(self):
        from core import orchestrator
        from generation_download_fixture import artifact
        from test_generation_settings import settings
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', root))
        for fault in ('missing_url', 'wait_404', 'late_foreign', 'incomplete'):
            with self.subTest(fault=fault), artifact(b'original-bytes') as url:
                state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1,
                                                   generation_settings=settings())
                run = state['run_id']
                state = orchestrator.patch_run_stage(run, 'add_ref_image', {
                    'design_id':'still', 'prompt':'固定灯塔镜头', 'title':'灯塔'})
                self.commands = commands = []
                def upstream(command):
                    commands.append(command)
                    if 'generate' in command:
                        if fault == 'missing_url':
                            return {'ok':True, 'data':{'task_id':'original'}}
                        if fault == 'incomplete':
                            return {'ok':True, 'data':{'task_id':'original', 'result_url':short_url}}
                        return {'ok':False,'error':{'code':'TASK_TIMEOUT','task_id':'original'}}
                    self.assertIn('original', command)
                    if 'wait' in command:
                        if fault == 'wait_404':
                            return {'ok':False, 'error':{'code':'NOT_FOUND'}}
                        return {'ok':True, 'data':{'task_id':'foreign', 'result_url':url}}
                    if fault == 'missing_url' and len(commands) == 2:
                        return {'ok':True,'data':{'status':'completed'}}
                    return {'ok':True, 'data':{'task_id':'original','status':'completed', 'result_url':url}}
                def execute(repair):
                    saved = orchestrator.load_run_state(run)
                    return executor._execute_single_design_image(run, orchestrator.run_dir_of(run),
                        saved['design_image_stage'][-1], '16:9', executor.load_adapter_policy(saved['generation_settings']),
                        None, False, upstream, is_repair=repair)
                with artifact(b'partial', mode='short') as short_url:
                    result = execute(False)
                self.assertEqual(result['status'], 'download_failed' if fault == 'incomplete' else 'halted')
                def original():
                    return orchestrator.load_run_state(run)['design_image_stage'][-1]
                self.assertEqual(original()['active_task_id'], 'original')
                recovered = execute(True)
                self.assertEqual(recovered['status'], 'completed')
                self.assertEqual(original()['active_task_id'], 'original')
                with patch.object(executor, 'save_run_state', side_effect=OSError('disk full')):
                    with self.assertRaises(OSError):
                        executor._merge_design_result(run, recovered, 1)
                self.assertEqual(original()['active_task_id'], 'original')
                recovered = execute(True)
                executor._merge_design_result(run, recovered, 1)
                self.assertFalse(any(key.startswith('active_task_') for key in original()))
                self.assertEqual([t['task_id'] for t in original()['takes']], ['original'])
                self.assertEqual(sum('generate' in cmd for cmd in commands), 1)
