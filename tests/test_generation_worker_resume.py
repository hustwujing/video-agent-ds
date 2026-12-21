"""No cloud calls. Exercise the same Worker boundary for images and videos."""
from contextlib import ExitStack, nullcontext
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('resume_worker',ROOT/'edit-worker/main.py')
worker = importlib.util.module_from_spec(spec)
with patch.object(sys,'path',[str(ROOT/'edit-worker'),*sys.path]):
    spec.loader.exec_module(worker)


def receipt(code, task=None):
    return {'status':'halted', 'error':{'code':code, 'data':{'task_id':task}}}


class Resume(unittest.TestCase):
    def execute(self, rows, *, domain='image', phase='await_provider', pending=None, cancel=False, fault=None, terminal=None, timing=None, snapshot_fault=None):
        job = dict(id='a'*32, conversation_id='b'*32, lease='c'*32, generation_domain=domain,
                   kind='run_generation', payload='{}', phase=phase, draft_workspace={}, run_id=None,
                   collection_retries=0, cancel_requested=cancel)
        job.update(timing or {})
        value = {'ok':False, 'design_results' if domain=='image' else 'video_results':rows}
        store = Mock()
        store.snapshot.return_value = {}
        store.snapshot.side_effect = snapshot_fault
        cursor = Mock()
        cursor.fetchone.return_value = {'workspace':{}}
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            (root/'tmp').mkdir()
            stack.enter_context(patch.object(worker,'DATA',root))
            stack.enter_context(patch.object(worker,'heartbeat',return_value=nullcontext(lambda:None)))
            stack.enter_context(patch('shared.library_paths.pinned_task',return_value=nullcontext()))
            stack.enter_context(patch('shared.generation_scope.clear_execution'))
            stack.enter_context(patch.object(worker.db,'tx',return_value=nullcontext(cursor)))
            stack.enter_context(patch.object(worker,'ObjectStore',return_value=store))
            process = stack.enter_context(patch.object(worker,'process',return_value=value,side_effect=fault))
            lookup = stack.enter_context(patch.object(worker.provider,'pending_attempts',
                                             return_value={'accepted':1} if pending is None else pending))
            stack.enter_context(patch.object(worker.provider,'attempts',return_value=[]))
            paused = stack.enter_context(patch.object(worker.media,'pause'))
            finish = stack.enter_context(patch.object(worker.media,'finish'))
            worker.execute_pinned_job(job)
            process.assert_called_once()
            if snapshot_fault:
                self.assertEqual(lookup.call_count, 2)
            lookup.assert_called_with(job)
            if terminal:
                paused.assert_not_called()
                finish.assert_called_once()
                self.assertTrue(finish.call_args.kwargs['failed'])
                self.assertEqual(finish.call_args.kwargs['result']['code'],terminal)
                return finish.call_args.kwargs['result']
            if fault is None and snapshot_fault is None:
                store.snapshot.assert_called_once()
                self.assertEqual(paused.call_args.args[3],{})
            finish.assert_not_called()
            paused.assert_called_once()
            self.assertIs(paused.call_args.args[0],job)
            return paused.call_args

    def test_failed_snapshot_keeps_original_receipt_and_never_reopens_generation(self):
        for domain in ('image', 'video'):
            rows = [receipt('RATE_LIMITED', 'original')]
            for pending, expected in [({}, 'provider_task_rate_limited'),
                                      ({'unknown': 1}, 'provider_submission_unknown'),
                                      ({'submitting': 1}, 'provider_submission_unknown')]:
                result = self.execute(rows, domain=domain, pending=pending, terminal=expected,
                                      snapshot_fault=FileNotFoundError('/private/path'))
                self.assertEqual(result['error']['side_effect_state'], 'unknown' if pending else 'accepted')
                self.assertEqual(result['publication_error']['code'], 'media_output_missing')
                self.assertNotIn('/private', str(result))
            paused = self.execute(rows, domain=domain, pending={'accepted': 1},
                                  snapshot_fault=ValueError('private'))
            self.assertEqual(paused.args[2], 'recover_provider')

    def test_preledger_only_requeues_known_running_original_inside_deadline(self):
        original = dict(receipt('PROVIDER_PENDING','original'), task_id='original', legacy_task_wait=True)
        timing = dict(processing_started_at=1000, observed_at=1100)
        limit = worker.configured('GENERATION_LEGACY_POLL_TIMEOUT_SECONDS') * 1000
        interval = worker.configured('GENERATION_POLL_SECONDS')
        for domain in ('image','video'):
            result = self.execute([original],pending={},domain=domain,timing=timing)
            self.assertEqual(result.args[1:3],(interval,'await_provider'))
            for args in ({}, {'timing':dict(timing,observed_at=1000+limit-interval*1000)},
                         {'timing':dict(timing,observed_at=999)}, {'timing':timing,'phase':'recover_provider'}):
                self.execute([original],pending={},domain=domain,terminal='provider_task_pending',**args)
            self.execute([dict(original,task_id='other')],pending={},domain=domain,
                         timing=timing,terminal='provider_task_pending')
            result = self.execute([original],domain=domain,timing=timing,cancel=True)
            self.assertEqual(result.args[2],'recover_provider')

    def test_completed_download_retries_only_original_image_and_video(self):
        from shared.errors import artifact_download_error
        for domain in ('image', 'video'):
            identity = 'design_id' if domain == 'image' else 'shot_id'
            row = {identity:'new-output', 'status':'download_failed', 'task_id':'existing',
                   'error':artifact_download_error('existing','transfer_timeout')}
            for phase in ('await_provider', 'recover_provider'):
                paused = self.execute([row], domain=domain, phase=phase, pending={})
                self.assertEqual(paused.args[2], 'recover_provider')
                self.assertTrue(paused.kwargs['collection_retry'])
            done = {identity:'saved', 'status':'completed', 'local_path':'finished.png'}
            terminal = self.execute([done, row], domain=domain, pending={},
                                    timing={'collection_retries':worker.configured('MEDIA_COLLECTION_RETRIES')},
                                    terminal='artifact_collection_failed')
            self.assertEqual(terminal['error']['phase'], 'collection')
            self.assertEqual(terminal['error']['side_effect_state'], 'completed')
            self.assertFalse(terminal['error']['retryable'])
            self.assertIn('下载超时', terminal['message'])
            self.assertEqual(terminal['design_results' if domain=='image' else 'video_results'][0][identity], 'saved')

    def test_mixed_download_and_pending_never_extend_collection_budget(self):
        from shared.errors import artifact_download_error
        failed = dict(status='download_failed', task_id='harbor',
                      error=artifact_download_error('harbor', 'transfer_incomplete'))
        for sibling in (receipt('PROVIDER_PENDING','hill'),receipt('GENERATION_NOT_SUBMITTED')):
            for rows in ([sibling,failed],[failed,sibling]):
                self.assertTrue(self.execute(rows, pending={}).kwargs['collection_retry'])
                wait = self.execute(rows, timing={'collection_retries':worker.configured('MEDIA_COLLECTION_RETRIES')})
                self.assertEqual(wait.args[1:3], (worker.configured('GENERATION_POLL_SECONDS'),'recover_provider'))
                self.assertFalse(wait.kwargs['collection_retry'])

    def test_preledger_download_cannot_requeue_on_workspace_identity_alone(self):
        from shared.errors import artifact_download_error
        row = dict(design_id='glass',status='download_failed',task_id='original',legacy_task_download=True,
                   error=artifact_download_error('original','transfer_timeout'))
        result = self.execute([row],pending={},terminal='artifact_collection_failed')
        self.assertFalse(result['error']['retryable'])
        self.assertIn('没有匹配',result['error']['guidance'])
        with patch.object(worker.provider,'attempts',return_value=[
                dict(item_id='glass', task_id='original',media_kind='image',state='completed')]):
            self.assertFalse(worker.legacy_download_is_untracked({},dict(design_results=[row])))

    def test_download_without_matching_identity_fails_closed(self):
        for task in ('other', '', None, 'x'*129):
            row = dict(status='download_failed',task_id=task,
                       error={'code':'DOWNLOAD_FAILED','data':{'task_id':'existing'}})
            terminal = self.execute([row], pending={}, terminal='artifact_identity_unconfirmed')
            self.assertEqual(terminal['error']['side_effect_state'], 'unknown')
            self.assertFalse(terminal['error']['retryable'])

    def test_legacy_download_failure_preserves_reason_without_repeating_raw_message(self):
        for domain in ('image','video'):
            row = dict(status='download_failed',task_id='original',
                       error=dict(code='DOWNLOAD_FAILED',message='https://private.invalid/secret'))
            self.assertEqual(self.execute([row],domain=domain,pending={}).args[2],'recover_provider')
            exhausted = self.execute([row],domain=domain,pending={},terminal='artifact_collection_failed',
                                     timing={'collection_retries':worker.configured('MEDIA_COLLECTION_RETRIES')})
            self.assertNotIn('secret',str(exhausted))

    def test_wait_and_collection_keep_normal_progress(self):
        for domain in ('image','video'):
            for code in ('PROVIDER_PENDING','COLLECTION_FAILED'):
                result = self.execute([receipt(code,'original')],domain=domain,
                                      pending={} if code=='COLLECTION_FAILED' else None)
                self.assertEqual(result.args[2],'await_provider')
                self.assertEqual(result.kwargs['collection_retry'],code=='COLLECTION_FAILED')

    def test_local_capacity_preserves_unsubmitted_targets(self):
        rows = [receipt('PROVIDER_CAPACITY'),receipt('GENERATION_NOT_SUBMITTED')]
        self.assertEqual(self.execute(rows,pending={}).args[2],'await_provider')
        self.assertEqual(self.execute(rows+[receipt('TASK_FAILED')]).args[2],'recover_provider')

    def test_capacity_exception_cannot_reopen_a_drain(self):
        for domain in ('image','video'):
            for phase,pending,expected in (
                ('await_provider',{},'await_provider'),
                ('await_provider',{'accepted':1},'recover_provider'),
                ('recover_provider',{'accepted':1},'recover_provider'),
                ('recover_provider',{'accepted':1,'unknown':1},'recover_provider'),
            ):
                with self.subTest(domain=domain,phase=phase,pending=pending):
                    fault = worker.OperationError(worker.PROVIDER['PROVIDER_CAPACITY'])
                    result = self.execute([],domain=domain,phase=phase,pending=pending,fault=fault)
                    self.assertEqual(result.args[2],expected)

    def test_capacity_exception_never_retries_unconfirmed_or_closed_requests(self):
        for pending in ({'unknown':1}, {'submitting':1}, {}):
            with self.subTest(pending=pending):
                self.execute([],phase='recover_provider',pending=pending,
                             fault=worker.OperationError(worker.PROVIDER['PROVIDER_CAPACITY']),
                             terminal=worker.PROVIDER['SUBMISSION_UNKNOWN'].code if pending else 'provider_capacity')

    def test_mixed_results_are_order_independent(self):
        for domain in ('image','video'):
            for code in ('SUBMISSION_UNKNOWN','TASK_FAILED','CONTENT_POLICY','PROVIDER_QUEUE_FULL','WORKER_EXCEPTION'):
                rows = [receipt('PROVIDER_PENDING','original'), receipt(code)]
                for order in (rows,rows[::-1]):
                    with self.subTest(domain=domain,code=code,first=order[0]['error']['code']):
                        self.assertEqual(self.execute(order,domain=domain).args[2],'recover_provider')

    def test_recovery_never_downgrades_or_opens_unknown_work(self):
        rows = [receipt('PROVIDER_PENDING','original')]
        for options in ({'phase':'recover_provider'}, {'cancel':True}, {'pending':{'accepted':1,'submitting':1}},
                        {'pending':{'accepted':1,'unknown':1}}, {'fault':TimeoutError()}):
            self.assertEqual(self.execute(rows,**options).args[2],'recover_provider')
        self.assertEqual(self.execute([receipt('PROVIDER_PENDING')]).args[2],'recover_provider')
        self.assertEqual(self.execute([receipt('PROVIDER_CAPACITY')],phase='recover_provider').args[2],
                         'recover_provider')
