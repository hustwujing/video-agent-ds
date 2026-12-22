"""Offline V4 entry contracts; real private files, controlled HTTP/SQL boundaries."""
from contextlib import redirect_stdout
from http.cookiejar import Cookie
import io
import json
from pathlib import Path
import signal
import socket
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import run_real_user_chaos_matrix as client_module
import run_real_v4_workflows as workflow
import user_case_journal as journal_module


class Response(io.BytesIO):
    def __init__(self, payload=b'{}', status=200, headers=None):
        super().__init__(payload)
        self.status = self.code = status
        self.headers = headers or {}


class V4WorkflowSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(patch.object(workflow, 'DATA', self.root))
        self.enterContext(patch.object(journal_module, 'DATA', self.root))
        self.enterContext(patch.object(workflow.db, 'tx', side_effect=AssertionError('No SQL')))
        self.enterContext(patch.object(socket, 'create_connection', side_effect=AssertionError('No network')))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))

    def flow(self):
        return workflow.Workflow('live_v4_script', self.root/'report.json')

    def test_gate_rejects_before_report_or_remote(self):
        with patch.dict(workflow.os.environ, {'XIAOBAI_RUN_REAL_V4': '0'}), patch.object(workflow, 'Workflow') as entry:
            with self.assertRaisesRegex(RuntimeError, 'XIAOBAI_RUN_REAL_V4'):
                workflow.main(['--case', 'script', '--output', str(self.root/'report.json')])
        entry.assert_not_called()

    def test_original_report_is_private_exclusive_and_cannot_escape_data(self):
        flow = self.flow()
        self.assertEqual(flow.output.stat().st_mode & 0o777, 0o600)
        self.assertTrue(flow.client.journal.path.is_file())
        with self.assertRaises(FileExistsError): self.flow()
        with self.assertRaises(ValueError): workflow.Workflow('live_v4_script', Path('/tmp/v4-must-not-create.json'))
        alias = self.root/'alias'; alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError): workflow.Workflow('live_v4_script', alias/'new.json')

    def test_submit_persists_exact_request_before_real_client_boundary(self):
        flow = self.flow(); flow.client.cid = 'a'*32
        def open_once(request, **kwargs):
            saved = json.loads(flow.output.read_text())
            intent = json.loads(flow.client.journal.path.read_text())['requests'][-1]
            self.assertEqual(intent['state'], 'intent'); self.assertEqual(intent['attempts'], 1)
            self.assertEqual(json.loads(intent['body']), saved['requests'][-1]['body'])
            self.assertEqual(request.data.decode(), intent['body'])
            return Response(b'{"turn_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}', 202)
        opener = Mock(); opener.open.side_effect = open_once
        with patch.object(workflow.urllib.request, 'build_opener', return_value=opener):
            request, result = flow.message('fixture text')
        opener.open.assert_called_once()
        self.assertEqual(result['turn_id'], 'b'*32)
        self.assertEqual(flow.report['requests'][0]['body']['request_id'], request['request_id'])
        self.assertFalse(flow.client.journal.blocked)

    def test_unknown_post_is_single_attempt_and_blocks_new_work(self):
        flow = self.flow(); flow.client.cid = 'a'*32
        opener = Mock(); opener.open.side_effect = TimeoutError('original unconfirmed')
        with patch.object(workflow.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaises(TimeoutError): flow.message('first')
            with self.assertRaises(RuntimeError): flow.message('second')
        opener.open.assert_called_once()
        self.assertEqual(len(flow.report['requests']), 1)
        self.assertEqual(flow.client.journal.state['requests'][0]['state'], 'unknown')
        with patch.object(flow.client, 'cleanup') as cleanup:
            flow.finalize(TimeoutError('original unconfirmed'))
        cleanup.assert_not_called()
        self.assertFalse(json.loads(flow.output.read_text())['passed'])

    def test_500_and_invalid_payload_are_not_retried(self):
        for index, (body, status) in enumerate(((b'{"error":"upstream"}', 500), (b'not-json', 202))):
            with self.subTest(status=status):
                flow = workflow.Workflow('live_v4_script', self.root/f'report-{index}.json'); flow.client.cid = 'a'*32
                opener = Mock(); opener.open.return_value = Response(body, status)
                with patch.object(workflow.urllib.request, 'build_opener', return_value=opener):
                    with self.assertRaises((RuntimeError, ValueError)): flow.message('original')
                opener.open.assert_called_once(); self.assertTrue(flow.client.journal.blocked)

    def test_known_ingress_rejection_preserves_original_body_and_request_id(self):
        flow = self.flow(); flow.client.cid = 'a'*32
        opener = Mock(); opener.open.side_effect = [Response(b'{"waiting":true}', 503), Response(b'{"turn_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}', 202)]
        with patch.object(workflow.urllib.request, 'build_opener', return_value=opener), patch.object(client_module.time, 'sleep'):
            flow.message('original')
        calls = opener.open.call_args_list
        self.assertEqual(len(calls), 2); self.assertEqual(calls[0].args[0].data, calls[1].args[0].data)
        self.assertEqual(len(flow.client.journal.state['requests']), 1)
        self.assertEqual(flow.client.journal.state['requests'][0]['attempts'], 2)

    def test_report_write_failure_prevents_submit(self):
        flow = self.flow(); flow.client.cid = 'a'*32
        with patch.object(workflow.os, 'fsync', side_effect=OSError('disk')), patch.object(flow.client, 'call') as send:
            with self.assertRaises(OSError): flow.message('original')
        send.assert_not_called(); self.assertTrue(flow.client.journal.blocked)
        with self.assertRaises(RuntimeError): flow.message('new')

    def test_post_receipt_save_failure_preserves_one_original_request(self):
        flow = self.flow(); flow.client.cid = 'a'*32
        sync = flow._sync; count = 0
        def sync_once(path):
            nonlocal count
            count += 1
            if count == 2: raise OSError('receipt disk')
            sync(path)
        opener = Mock(); opener.open.return_value = Response(b'{"turn_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}',202)
        with patch.object(flow, '_sync', side_effect=sync_once), \
                patch.object(workflow.urllib.request,'build_opener',return_value=opener):
            with self.assertRaises(OSError): flow.message('original')
            with self.assertRaises(RuntimeError): flow.message('next')
        opener.open.assert_called_once(); self.assertTrue(flow.client.journal.blocked)
        self.assertEqual(flow.client.journal.state['requests'][0]['receipt']['turn_id'],'b'*32)
        self.assertEqual(len(flow.report['requests']), 1)

    def test_start_uses_shared_durable_owner_registration(self):
        flow = self.flow()
        def start(title):
            saved = json.loads(flow.output.read_text())
            self.assertEqual(saved['request_journal'], str(flow.client.journal.path))
            flow.client.uid='b'*32; flow.client.cid='a'*32; flow.client.username='real-user-owned'
        with patch.object(flow.client, 'start', side_effect=start) as call:
            flow.start()
        call.assert_called_once_with('live_v4_script')
        self.assertEqual(json.loads(flow.output.read_text())['owner_id'], 'b'*32)

    def test_upload_uses_shared_original_intent_and_preserves_hash(self):
        flow = self.flow(); content = b'original notes'
        with patch.object(flow.client, 'upload', return_value='a'*32) as upload:
            self.assertEqual(flow.upload('notes.txt', content), 'a'*32)
        upload.assert_called_once_with('notes.txt', content)
        self.assertEqual(flow.report['upload']['sha256'], workflow.hashlib.sha256(content).hexdigest())

    def test_preview_keeps_head_range_full_and_unauthenticated_checks(self):
        flow = self.flow()
        responses = [(200,b'',{'Content-Length':'4'}), (206,b'abcd',{'Content-Range':'bytes 0-3/4'}),
                     (200,b'abcd',{'Content-Type':'image/png'}), (401,b'{}',{})]
        card={'id':'gate', 'options':[{'media':[{'url':'/api/preview/frozen'}]}]}
        with patch.object(flow, 'read_preview', side_effect=responses) as read:
            flow.preview(card)
        self.assertEqual(read.call_count, 4)
        self.assertEqual(read.call_args_list[-1].kwargs, {'authenticated': False})
        self.assertEqual(flow.report['steps'][0]['statuses'], [200,206,200])
        self.assertEqual(flow.report['steps'][0]['unauthenticated_status'], 401)

    def test_preview_bytes_must_share_the_head_and_range_identity(self):
        flow = self.flow()
        card = {'id':'gate', 'options':[{'media':[{'url':'/api/preview/frozen'}]}]}
        for span, body in [('bytes 1-3/4', b'abcd'), ('bytes 0-3/4', b'dcba'), ('bytes 0-3/4', b'abcde')]:
            with self.subTest(span=span, body=body), patch.object(flow, 'read_preview', side_effect=[
                    (200, b'', {'Content-Length':'4'}), (206, b'abcd', {'Content-Range':span}),
                    (200, body, {'Content-Type':'image/png'})]), self.assertRaises(AssertionError):
                flow.preview(card)

    def test_signed_head_preserves_method_and_sends_no_app_credentials(self):
        flow = self.flow()
        origin = 'https://files.invalid'
        first, second = Mock(), Mock()
        first.open.return_value = Response(b'', 307, {'Location': origin + '/object?X-Amz-Signature=test'})
        second.open.return_value = Response(b'', 200, {'Content-Length':'4'})
        with patch.object(workflow, 'boss_public_origin', return_value=origin), \
                patch.object(workflow.urllib.request, 'build_opener', side_effect=[first, second]):
            result = flow.read_preview('HEAD', workflow.BASE + '/api/preview',
                                       {'Cookie':'test', 'Authorization':'test'})
        self.assertEqual(result[:2], (200, b''))
        request = second.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'HEAD')
        self.assertEqual(request.header_items(), [])

    def test_preview_origin_redirect_byte_and_time_bounds(self):
        flow = self.flow()
        with self.assertRaises(ValueError): flow.read_preview('GET', 'https://other.invalid/media', authenticated=False)
        opener = Mock(); opener.open.return_value = Response(b'x'*(8*1024*1024+1),200)
        with patch.object(workflow.urllib.request, 'build_opener', return_value=opener) as build:
            with self.assertRaises(ValueError): flow.read_preview('GET', workflow.BASE+'/api/preview')
        self.assertIsNone(build.call_args.args[-1].redirect_request(None,None,None,None,None,None))
        class Slow(Response):
            def read(self, count): time.sleep(.2); return b'x'
        opener.open.return_value=Slow()
        before=signal.getsignal(signal.SIGALRM)
        with patch.object(workflow.urllib.request, 'build_opener', return_value=opener), \
                patch.object(flow.client,'remaining',return_value=.02):
            with self.assertRaises(TimeoutError): flow.read_preview('GET',workflow.BASE+'/api/preview')
        self.assertEqual(signal.getsignal(signal.SIGALRM),before)

    def test_authenticated_storage_redirect_preserves_only_range(self):
        flow = self.flow()
        origin = 'https://files.invalid'
        location = origin + '/object?X-Amz-Signature=test'
        first, second = Mock(), Mock()
        first.open.return_value = Response(b'', 307, {'Location': location})
        second.open.return_value = Response(b'ab', 206, {'Content-Range': 'bytes 0-1/4'})
        with patch.object(workflow, 'boss_public_origin', return_value=origin), \
                patch.object(workflow.urllib.request, 'build_opener', side_effect=[first, second]) as build:
            result = flow.read_preview('GET', workflow.BASE + '/api/preview',
                                       {'Cookie': 'test', 'Authorization': 'test', 'Range': 'bytes=0-127'})
        self.assertEqual(result[:2], (206, b'ab'))
        self.assertEqual(len(build.call_args.args), 1)
        self.assertEqual(second.open.call_args.args[0].header_items(), [('Range', 'bytes=0-127')])
        self.assertEqual(second.open.call_args.args[0].full_url, location)

    def test_storage_redirect_rejects_other_origins_chains_and_unsigned_links(self):
        flow = self.flow()
        origin = 'https://files.invalid'
        signed = '/object?X-Amz-Signature=test'
        with patch.object(workflow, 'boss_public_origin', return_value=origin):
            for location in (origin + '.evil' + signed, origin + '@evil' + signed, origin + '/unsigned',
                             'http://files.invalid' + signed, origin + signed + '#fragment', None):
                with self.assertRaises(ValueError):
                    flow.storage_request(location, {})
            opener = Mock()
            opener.open.side_effect = [Response(b'', 307, {'Location': origin + signed}) for _ in range(4)]
            with patch.object(workflow.urllib.request, 'build_opener', return_value=opener):
                for method, auth in [('GET', False), ('HEAD', False)]:
                    status, _, _ = flow.read_preview(method, workflow.BASE + '/api/preview', authenticated=auth)
                    self.assertEqual(status, 307)
                self.assertEqual(opener.open.call_count, 2)
                with self.assertRaises(ValueError):
                    flow.read_preview('GET', workflow.BASE + '/api/preview')
                self.assertEqual(opener.open.call_count, 4)

    def test_anonymous_preview_sends_no_original_cookie(self):
        flow = self.flow()
        cookie=Cookie(0,'session','test-only',None,False,'127.0.0.1',False,False,'/',True,False,None,True,None,None,{},False)
        flow.client.cookies.set_cookie(cookie)
        opener=Mock();opener.open.return_value=Response(b'{}',401)
        with patch.object(workflow.urllib.request,'build_opener',return_value=opener):
            flow.read_preview('GET',workflow.BASE+'/api/preview',authenticated=False)
        self.assertFalse(opener.open.call_args.args[0].has_header('Cookie'))

    def test_success_requires_cleanup_and_durable_receipt(self):
        flow = self.flow(); flow.report['business_passed']=True
        def cleanup():
            self.assertEqual(json.loads(flow.output.read_text())['cleanup'],'intent')
            return True
        with patch.object(flow.client,'cleanup',side_effect=cleanup): flow.finalize()
        self.assertTrue(json.loads(flow.output.read_text())['passed'])
        self.assertTrue(json.loads(self.stdout.getvalue().splitlines()[-1])['passed'])

    def test_cleanup_failure_preserves_business_and_reports_failure(self):
        flow = self.flow(); flow.report['business_passed']=True
        with patch.object(flow.client,'cleanup',side_effect=TimeoutError('cleanup')):
            with self.assertRaises(TimeoutError): flow.finalize()
        saved=json.loads(flow.output.read_text())
        self.assertTrue(saved['business_passed']);self.assertFalse(saved['passed']);self.assertFalse(saved['cleanup_complete'])

    def test_original_failure_survives_report_failure_and_does_not_cleanup(self):
        flow=self.flow();original=ValueError('business')
        with patch.object(flow,'save',side_effect=OSError('evidence')),patch.object(flow.client,'cleanup') as cleanup:
            flow.finalize(original)
        cleanup.assert_not_called();self.assertTrue(original.__notes__)
        self.assertFalse(json.loads(self.stdout.getvalue().splitlines()[-1])['passed'])

    def test_main_preserves_original_error_and_emits_actual_selector(self):
        original = ValueError('original registration failure')
        with patch.dict(workflow.os.environ, {'XIAOBAI_RUN_REAL_V4':'1'}), \
                patch.object(workflow.Workflow,'start',side_effect=original), \
                patch.object(workflow.Client,'cleanup') as cleanup:
            with self.assertRaises(ValueError) as caught:
                workflow.main(['--case','script','--output',str(self.root/'report.json')])
        self.assertIs(caught.exception,original);cleanup.assert_not_called()
        result=json.loads(self.stdout.getvalue().splitlines()[-1])
        self.assertEqual(result['case'],'live_v4_script');self.assertFalse(result['passed'])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL),(0.,0.))

    def test_mutation_and_step_report_limits_precede_calls(self):
        flow=self.flow();flow.client.cid='a'*32;flow.report['requests']=[{}]*32
        with patch.object(flow.client,'call') as call:
            with self.assertRaises(ValueError):flow.message('overflow')
        call.assert_not_called();flow.report['steps']=[{}]*24
        with self.assertRaises(ValueError):flow.step('overflow')


if __name__ == '__main__':
    unittest.main()
