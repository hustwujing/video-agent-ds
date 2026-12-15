"""Local files, serial HTTP and kernel limits only; no SQL or cloud."""
from contextlib import contextmanager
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


if __name__=='__main__':unittest.main()
