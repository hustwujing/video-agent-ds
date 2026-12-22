"""Local files, serial HTTP and kernel limits only; no SQL or cloud."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import time
import unittest
from unittest.mock import patch

from material_export_acceptance import Journal, ExportEvidence, call_once, cleanup, read_private, write_new
from run_real_material_exports import ExportClient, browser_command, _run


class ExportJournal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def test_original_intent_and_private_bytes_are_not_overwritten(self):
        from check_live_export_contract import cookies
        journal = Journal(self.folder/'result.json', 'all')
        journal.bind_owner('a'*32, cookies('private-original-fixture'))
        body = journal.intent('all', [])
        durable = read_private(journal.directory/'journal-003.json')
        self.assertEqual(durable['requests'][0]['body'], body)
        with self.assertRaises(ValueError): journal.intent('all', [])
        with self.assertRaises(FileExistsError): write_new(journal.directory/'session.json', {})
        linked = self.folder/'link.json'; linked.symlink_to(journal.directory/'session.json')
        with self.assertRaises(OSError): read_private(linked)
        with patch('material_export_acceptance.db.tx', side_effect=AssertionError('must not query')):
            self.assertFalse(cleanup(journal, ExportClient())['cleanup_complete'])

    def test_failed_intent_directory_sync_prevents_http_submission(self):
        from check_live_export_contract import cookies
        journal = Journal(self.folder/'result.json', 'all')
        journal.bind_owner('a'*32, cookies('private-original-fixture'))
        with patch('material_export_acceptance.sync_directory', side_effect=OSError('controlled sync failure')):
            with self.assertRaises(OSError): journal.intent('all', [])
        self.assertIsNone(journal.state['requests'][0]['job_id'])

    def test_browser_receipt_wrong_owner_or_missing_receipt_is_rejected(self):
        from check_live_export_contract import cookies
        journal = Journal(self.folder/'result.json', 'selected')
        journal.bind_owner('a'*32, cookies('private-original-fixture'))
        journal.intent('selected', ['b'*32]); journal.accepted('c'*32)
        write_new(journal.directory/'browser-intent.json', {'owner_id':'a'*32,
            'body':{'request_id':'e'*32, 'scope':'selected','item_ids':['b'*32]}})
        with self.assertRaises(FileNotFoundError): journal.browser_receipt()
        write_new(journal.directory/'browser-receipt.json', {'owner_id':'f'*32,'request_id':'e'*32,'job_id':'d'*32})
        with self.assertRaises(ValueError): journal.browser_receipt()
        self.assertEqual(len(journal.state['requests']),1)

    def test_original_business_exception_survives_secondary_save_failure(self):
        journal = Journal(self.folder/'result.json','all');journal.state['resource_bounds']={}
        class Evidence:
            def call(self,name,invoke,summarize):
                if name == 'register_owned_export_account':raise RuntimeError('original controlled failure')
                return invoke()
        with patch.object(journal,'save',side_effect=OSError('secondary evidence failure')):
            with self.assertRaisesRegex(RuntimeError,'original controlled failure'):
                _run('all', journal.output, journal, Evidence())
        self.assertFalse(journal.state['cleanup_complete'])

    def test_business_success_does_not_claim_remote_process_complete(self):
        journal=Journal(self.folder/'result.json','all');journal.state['report']={'passed':True}
        logs=[]
        for role in ('api','media','dsh','gateway'):
            path=self.folder/(role+'.log');path.write_bytes(b'');logs.append((role,path))
        sink=io.StringIO()
        with ExportEvidence('local_export',journal,logs) as evidence:
            evidence.stream=sink
            evidence.call('count_local_original_files',lambda:len(logs),lambda n:{'result_category':'files','result_count':n})
        receipts=[json.loads(line) for line in sink.getvalue().splitlines() if line.startswith('{')]
        claim=next(row for row in receipts if 'acceptance' in row)
        self.assertTrue(claim['passed'])
        self.assertFalse(claim['acceptance']['process_logs']['complete'])
        self.assertFalse(claim['acceptance']['tool_routing']['complete'])

    def test_live_ingress_preserves_registration_cookie_path(self):
        from run_real_material_exports import export_base
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                seen.append(self.path)
                self.send_response(201)
                self.send_header('Set-Cookie', 'xiaobai_session=fixture; HttpOnly; Path=/studio/')
                self.end_headers()
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200 if self.headers.get('Cookie') == 'xiaobai_session=fixture' else 401)
                self.end_headers()
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            try:
                base = 'http://127.0.0.1:%d/studio/' % server.server_port
                with patch.dict(os.environ, XIAOBAI_REAL_FRONTEND=base):
                    client = ExportClient()
                    client.export_base = export_base()
                    client.call('POST', '/api/register', {})
                    client.call('GET', '/api/library/items')
                self.assertEqual(seen, ['/studio/api/register', '/studio/api/library/items'])
                with patch.dict(os.environ, XIAOBAI_REAL_FRONTEND='http://unsafe.invalid/studio'):
                    with self.assertRaises(ValueError):
                        export_base()
            finally:
                server.shutdown()

    def test_initial_archive_bound_and_identity(self):
        from run_real_material_exports import download_initial_archive
        from shared.material_export_delivery import local_prefix

        client, uid, key = ExportClient(), 'a' * 32, 'b' * 32
        original = b'Z' * (1024**2 + 3)
        ref = dict(prefix=local_prefix(key), size=len(original), sha256=hashlib.sha256(original).hexdigest())
        destination = self.folder / 'fixture.zip'
        reads = []

        class Body(io.BytesIO):
            status = 200
            headers = {}

            def read(self, size):
                reads.append(size)
                return super().read(size)

        def download(limit=len(original)):
            return download_initial_archive(client, uid, key, ref, destination, limit)

        with (patch('run_real_material_exports.open_archive') as opened,
              patch('run_real_material_exports.exports.get') as lookup):
            with self.assertRaisesRegex(ValueError, 'before download'):
                download(len(original) - 1)
            opened.assert_not_called()
            self.assertFalse(destination.exists())
            for body, error in ((original[:-1], 'short read'), (original + b'overflow', 'excess bytes'),
                                (original[:-1] + b'!', 'SHA-256 mismatch')):
                reads.clear()
                opened.return_value = Body(body)
                with self.assertRaisesRegex(AssertionError, error) as caught:
                    download()
                note = json.loads(caught.exception.__notes__[0])
                self.assertEqual(note['stage'], 'initial_archive_get')
                self.assertEqual(note['received_bytes'], min(len(body), len(original) + 1))
                if error == 'excess bytes':
                    self.assertEqual(reads, [1024**2, 4])
                    self.assertEqual(destination.read_bytes(), original[:1024**2])
                destination.unlink()
            lookup.assert_not_called()
            opened.return_value = Body(original)
            lookup.return_value = {'result_ref': json.dumps(dict(ref, sha256='f' * 64))}
            with self.assertRaisesRegex(AssertionError, 'original task reference changed'):
                download()
            destination.unlink()
            opened.return_value = Body(original)
            lookup.return_value = {'result_ref': json.dumps(ref)}
            self.assertEqual(download(), (lookup.return_value, len(original), ref['sha256']))
            self.assertEqual(destination.read_bytes(), original)
            self.assertEqual((opened.call_count, lookup.call_count), (5, 2))
            opened.assert_called_with(client, key, ref)
            lookup.assert_called_with(uid, key)
            with self.assertRaises(FileExistsError):
                download()
            self.assertEqual(opened.call_count, 5)

    def test_private_archive_distinguishes_short_excess_corruption_and_partial_status(self):
        from run_real_material_exports import verify_private_archive
        remote = {'size': 4, 'sha256': hashlib.sha256(b'good').hexdigest()}
        key = 'a'*32
        client = ExportClient()
        def fixture(*_):
            response = io.BytesIO(payload)
            response.headers = {'Content-Length':str(max(4,len(payload)))}
            response.status = status
            return response
        with patch('run_real_material_exports.open_archive', side_effect=fixture) as opened:
            for size in (-2, True, 2**42):
                with self.assertRaisesRegex(ValueError, 'before download'):
                    verify_private_archive(client, key, dict(remote, size=size))
            for status, payload, reason in (
                (200, b'go', 'short read, expected_bytes=4 actual_bytes=2'),
                (200, b'goodlong', 'excess bytes, expected_bytes=4 actual_bytes=5'),
                (200, b'bad!', 'SHA-256 mismatch at equal length, bytes=4'),
                (206, b'good', 'unexpected HTTP 206'),
            ):
                with self.assertRaisesRegex(AssertionError, reason) as caught:
                    verify_private_archive(client, key, remote)
                self.assertNotIn('private', str(caught.exception))
                note, = caught.exception.__notes__
                self.assertNotIn('private', note)
                metrics = json.loads(note)
                self.assertEqual(metrics['phase'], 'headers' if status == 206 else 'verify')
                self.assertEqual(metrics['status'], status)
                self.assertEqual(metrics['declared_bytes'], max(4, len(payload)))
                self.assertEqual(metrics['received_bytes'], 0 if status == 206 else min(5, len(payload)))
                if status == 200:
                    self.assertLessEqual(metrics['headers_ms'], metrics['first_block_ms'])
                    self.assertLessEqual(metrics['last_block_ms'], metrics['elapsed_ms'])
                else:
                    self.assertIsNone(metrics['first_block_ms'])
            status, payload = 200, b'good'
            self.assertEqual(verify_private_archive(client, key, remote), 4)
            self.assertEqual(opened.call_count,5)

    @patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET':'owned', 'XIAOBAI_BOS_PREFIX':'fixture',
                             'XIAOBAI_BOS_PUBLIC_ENDPOINT':'https://boss.example.invalid'})
    def test_private_archive_one_boss_hop_drops_session_preserves_verb_and_range(self):
        from run_real_material_exports import open_archive
        from check_live_export_contract import cookies
        from shared.objects import ObjectStore
        import urllib.error
        import urllib.request
        seen = []
        key = 'a'*32
        ref = {'prefix':'fixture/material-exports/v2/'+key, 'size':4, 'sha256':'b'*64}
        origin = 'https://boss.example.invalid'
        expected = (origin + '/owned/' + ObjectStore.key(ref)
                    + '?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=fixture'
                      '&X-Amz-SignedHeaders=host&X-Amz-Expires=10&X-Amz-Date=20241221T000000Z'
                      '&X-Amz-Signature=' + 'a'*64)
        from email.message import Message
        from urllib.response import addinfourl
        client = ExportClient()
        client.cookies = cookies('private')
        client.export_base = 'http://127.0.0.1/owned'
        target = expected
        repeat = False
        def fixture(handler, request):
            first = request.full_url == client.export_base + '/api/library/exports/' + key + '/download'
            if not first:
                self.assertTrue(request.full_url == expected)
            method = request.get_method()
            seen.append((method, request.get_header('Cookie'), request.get_header('Range')))
            headers=Message()
            status=200 if method=='HEAD' else 206
            if first or repeat:
                status=307
                headers['Location']=target
                headers['Cache-Control']='private, no-store'
                headers['Referrer-Policy']='no-referrer'
            result=addinfourl(io.BytesIO(),headers,request.full_url,code=status)
            result.msg='fixture'
            return result
        with patch.object(urllib.request.HTTPSHandler,'https_open',fixture), patch.object(urllib.request.HTTPHandler,'http_open',fixture):
            with open_archive(client, key, ref, method='HEAD') as result:
                self.assertEqual(result.status, 200)
            with open_archive(client, key, ref, partial=True) as result:
                self.assertEqual(result.status, 206)
            self.assertEqual(seen, [('HEAD','xiaobai_session=private',None),('HEAD',None,None),
                                     ('GET','xiaobai_session=private','bytes=0-3'),('GET',None,'bytes=0-3')])
            repeat = True
            with self.assertRaises(urllib.error.HTTPError) as caught:
                open_archive(client,key,ref)
            caught.exception.close()
            self.assertEqual(len(seen),6)
            for target in (expected.replace(origin,'https://unexpected.invalid'), expected+'&X-Amz-Expires=20',
                           expected.replace('/owned/', '/other/'), expected.replace(key,'b'*32),
                           expected.replace('https:', 'http:'), expected+'x'*8192):
                with self.assertRaises(AssertionError):
                    open_archive(client,key,ref)
            self.assertEqual(len(seen),12)

    def test_private_archive_diagnostics_keep_http_and_stream_failures(self):
        import http.client
        import urllib.error
        from run_real_material_exports import verify_private_archive

        client=ExportClient()
        key='a'*32
        class Interrupted(io.BytesIO):
            def read(self,*_):
                raise http.client.IncompleteRead(b'a')
        def fixture(*_):
            if status == 403:
                raise urllib.error.HTTPError('https://example.invalid',403,'Forbidden',{},io.BytesIO())
            response=Interrupted()
            response.status=200
            response.headers={'X-Private':'private'}
            return response
        with patch('run_real_material_exports.open_archive',side_effect=fixture) as opened:
            for status, phase, kind in ((403, 'headers', urllib.error.HTTPError),
                                        (200, 'body', http.client.IncompleteRead)):
                with self.assertRaises(kind) as caught:
                    verify_private_archive(client, key, {'size': 4, 'sha256': '0' * 64})
                if status == 403:
                    caught.exception.close()
                note, = caught.exception.__notes__
                self.assertNotIn('private', note)
                metrics = json.loads(note)
                self.assertEqual((metrics['phase'], metrics['status']), (phase, status))
                self.assertIsNone(metrics['declared_bytes'])
            self.assertEqual(opened.call_count,2)

    def test_total_http_deadline_stops_trickled_headers_and_body_without_retry(self):
        for phase in ('headers','body'):
            calls=[]
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def do_POST(self):
                    calls.append(self.path)
                    try:
                        if phase=='body':
                            self.send_response(200);self.send_header('Content-Length','1000');self.end_headers()
                        else:self.wfile.write(b'HTTP/1.1 200 OK\r\nX-Test: ')
                        for _ in range(100):
                            self.wfile.write(b'x');self.wfile.flush();time.sleep(.03)
                    except (BrokenPipeError,ConnectionResetError,OSError):pass
            server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                start=time.monotonic()
                with patch('run_real_user_chaos_matrix.BASE','http://127.0.0.1:'+str(server.server_port)):
                    with self.assertRaises(TimeoutError):call_once(ExportClient(),'POST','/api/library/exports',{},timeout=.2)
                self.assertLess(time.monotonic()-start,1.5);self.assertEqual(calls,['/api/library/exports'])
            finally:server.shutdown();server.server_close();thread.join(timeout=2)

    def test_browser_children_inherit_kernel_file_write_bound(self):
        path=self.folder/'oversized.bin'
        # Reuse the exact exec wrapper, substituting only its final child command
        # with a local Node writer; no browser or remote operation is involved.
        fixture=self.folder/'write.cjs';fixture.write_text("require('fs').writeFileSync(process.argv[2],Buffer.alloc(8192))")
        command=browser_command(1024)
        command[2]=command[2].replace("['node',sys.argv[2]]","['node',sys.argv[2],sys.argv[3]]")
        command[-1]=str(fixture);command.append(str(path))
        result=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=5)
        self.assertNotEqual(result.returncode,0)
        self.assertLessEqual(path.stat().st_size,1024)


    def test_bound_export_evidence_rejects_cross_job_attempt_or_unrelated_auth(self):
        from scripts.real_machine_acceptance import ProcessCollector, evaluate_collected, FileLogCapture
        from scripts.real_machine_acceptance import REQUIRED_CHECKS
        import copy
        journal = Journal(self.folder/'real.json', 'all')
        job = 'a'*32
        journal.state.update(requests=[{'job_id':job}], report={'business_passed':True, 'passed':True})
        paths = {role:self.folder/(role+'.log') for role in ('api','media','dsh','gateway')}
        for path in paths.values():
            path.touch()
        collector = ProcessCollector()
        collector.add_source('process_output')
        outer = FileLogCapture(list(paths.values()), collector)
        case = next(row for row in json.loads((Path(__file__).parent/'real_machine_cases.json').read_text())['cases']
                    if row['id']=='RM-EXPORT-LIVE-002')
        def archive(original, client, *, receipt):
            receipt.update(request_id='b'*32, trace_id='c'*32)
            event = dict(service='api', event='http.server.end', method='GET', route='/api/library/exports',
                         status=401, response_complete=True, client_disconnected=False, timing_scope='http_response',
                         error_phase='authorization', auth_rejection_reason='session_not_found', **receipt)
            paths['api'].write_text(json.dumps(event)+'\n')
            original.state['cleanup_complete'] = True
            return {'cleanup_complete':True}
        sink = io.StringIO()
        evidence = ExportEvidence(case['selector'], journal, list(paths.items()))
        evidence.stream = sink
        with evidence:
            evidence.phase('submission', 1)
            with paths['media'].open('a') as stream:
                for index, phase in enumerate(('pack',)):
                    for outcome in ('started','committed'):
                        event = dict(service='media-worker', event='material.export.stage', job_id=job, phase=phase,
                                     call_id=str(index)*32, outcome=outcome)
                        stream.write(json.dumps(event)+'\n')
            for check in REQUIRED_CHECKS:
                evidence.assertion(check, lambda:{'result_count':1})
            evidence.private_verified(job, 123)
            evidence.phase('delivery', 1)
            evidence.preserve_business_logs()
            journal.state['business_passed'] = True
            with patch('material_export_acceptance.cleanup', side_effect=archive):
                evidence.call('cleanup_original_export_fixture', lambda:evidence.cleanup_fixture(None),
                              lambda result:{'result_category':'done','result_count':int(result['cleanup_complete'])})
            evidence.phase('cleanup', 1)
        collector.feed('process_output', sink.getvalue().encode())
        collector.finish_source('process_output')
        outer.finish()
        claim = collector.claims[case['selector']]
        original = collector.report()
        verdict = evaluate_collected(case, claim, original, single_selector=True)
        self.assertEqual(verdict['status'], 'passed', verdict)
        for mutation in ('attempt','job','duplicate','unrelated','incomplete','role','missing','wrong_object'):
            bad = copy.deepcopy(original)
            stages = [r for r in bad['observations'] if r['event']=='material.export.stage']
            auth = next(r for r in bad['observations'] if r.get('export_revoked_session'))
            if mutation=='attempt': stages[0]['identities']['call_id'] = 'e'*32
            if mutation=='job': stages[0]['identities']['job_id'] = 'e'*32
            if mutation=='duplicate': bad['observations'].append(auth)
            if mutation=='unrelated': auth['identities']['request_id'] = 'e'*32
            if mutation=='incomplete': auth.pop('export_revoked_session')
            if mutation=='role': stages[0]['source_id'] = 'process_output'
            if mutation=='missing': bad['observations'].remove(stages[-1])
            if mutation=='wrong_object':
                failed = next(r for r in bad['observations'] if r['event']=='material.export.private_verified')
                failed['identities']['job_id'] = 'd'*32
            self.assertNotEqual(evaluate_collected(case, claim, bad, single_selector=True)['status'],'passed', mutation)

    def test_export_telemetry_failure_does_not_replay_finish(self):
        from shared.material_export_worker import observe_stage
        with patch('shared.telemetry.event', side_effect=OSError('log unavailable')) as event:
            observe_stage({'job_key':'a'*32,'lease':'b'*32}, 'pack', 'committed')
            event.assert_called_once()
            self.assertNotIn('b'*32, str(event.call_args))


if __name__=='__main__':unittest.main()
