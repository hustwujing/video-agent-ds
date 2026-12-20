"""Owned HTTP/process faults; no public upstream or paid requests."""
import errno
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from shared import business, failure_diagnostics, telemetry, process
from shared.error_diagnostics import ResponseProbe, exception_details, safe_diagnostic
from shared.errors import OperationError
from scripts.real_machine_hooks import DirectToolEvidence
import test_vision_stream as streaming

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_ERRORS = [{
    'code': 'vision_failed', 'phase': 'image_analysis',
    'injection_point': 'owned_model_response', 'reason': 'vision_failed',
    'min_count': 7, 'max_count': 7,
    'expected_data_by_event': {'vision.end': {'response_bytes': 128}},
}]
CHILD = '''import sys, json
from http.client import HTTPConnection
from unittest.mock import patch
from shared import vision
from shared.errors import OperationError
with patch.object(vision, 'HTTPSConnection', side_effect=lambda host,timeout: HTTPConnection('127.0.0.1',int(sys.argv[1]),timeout=timeout)):
    try:
        result=vision.complete([{'role':'user','content':'PRIVATE_PROMPT'}],request_id='owned-model')
        print(json.dumps({'ok':True,'result':result}))
    except OperationError as error:
        print(json.dumps({'ok':False,'failure':error.failure.public()}))
'''


class BoundaryDiagnostics(unittest.TestCase):
    def test_structural_causes_are_bounded_and_do_not_stringify_secrets(self):
        class SensitiveError(RuntimeError):
            def __str__(self):
                raise AssertionError('Do not stringify')
        try:
            try:
                raise OSError(errno.ENOSPC, 'PRIVATE_TOKEN')
            except OSError as error:
                raise SensitiveError() from error
        except SensitiveError as error:
            error.__cause__.__cause__ = error
            result = exception_details(error)
        self.assertEqual([r['type'] for r in result['exception_chain']], ['SensitiveError', 'OSError'])
        self.assertEqual(result['exception_chain'][1]['errno'], errno.ENOSPC)
        self.assertNotIn('PRIVATE', json.dumps(result))
        probe = ResponseProbe()
        try:
            probe.decode(b'{"PRIVATE_PAYLOAD":')
        except ValueError as error:
            diagnostic = probe.snapshot(error)
        self.assertEqual(diagnostic['exception_chain'][0]['json_pos'], 19)
        self.assertNotIn('PRIVATE_PAYLOAD', json.dumps(diagnostic))
        dirty = {**diagnostic, 'job_id':'forged', 'body':'PRIVATE', 'exception_chain':[
            {'type':'ValueError','message':'PRIVATE','sites':[{'file':'/secret/path','line':True,'locals':'PRIVATE'}]}]*10}
        safe = safe_diagnostic(dirty)
        self.assertEqual(len(safe['exception_chain']), 3)
        self.assertNotIn('PRIVATE', json.dumps(safe)); self.assertNotIn('/secret', json.dumps(safe))

    def test_real_model_diagnostics_cross_process_boundary(self):
        streaming.Streaming.setUpClass()
        self.addCleanup(streaming.Streaming.tearDownClass)
        server = streaming.Streaming.server
        malformed = [(b'<html>PRIVATE_BODY</html>', 'json'), (b'\xffPRIVATE', 'utf8'),
                     (b'[]', 'root'), (b'{"choices":{}}', 'choices'),
                     (b'{"choices":[]}', 'first_choice'),
                     (b'{"choices":[{"message":[]}]}', 'message'),
                     (b'{"choices":[{"message":{"content":null}}]}', 'content')]
        with DirectToolEvidence(self._testMethodName, {'job_id':'owned-host'}) as evidence:
            for raw, phase in malformed:
                raw = raw.ljust(128, b' ')
                server.requests = 0
                server.case = {'content_type':'application/json','parts':[raw]}
                def invoke():
                    child = subprocess.run([sys.executable,'-c',CHILD,str(server.server_port)],cwd=ROOT,
                        env={**os.environ,'PYTHONPATH':str(ROOT),'XIAOBAI_SERVICE':'edit-cli',
                             'BILIBILI_LLM_GATEWAY_API_KEY':'PRIVATE_KEY','XIAOBAI_LOG_LEVEL':'INFO'},
                        capture_output=True,text=True,timeout=10,check=True)
                    result = json.loads(child.stdout)
                    self.assertEqual(result['failure']['side_effect_state'],'unknown')
                    self.assertFalse(result['failure']['retryable'])
                    rows=[json.loads(line) for line in child.stderr.splitlines() if line.startswith('{')]
                    end=next(row for row in rows if row['event']=='vision.end')
                    self.assertEqual(end['diagnostic']['parse_phase'],phase)
                    self.assertTrue(end['diagnostic']['exception_chain'])
                    self.assertEqual(end['diagnostic']['http_status'],200)
                    self.assertEqual(end['response_bytes'],128)
                    self.assertLess(len(json.dumps(end['diagnostic'])),6000)
                    self.assertNotIn('PRIVATE',json.dumps(rows))
                    with telemetry.bind(job_id='owned-host'):
                        for row in rows:
                            row['job_id']='forged-child'
                            business._forward_child_line(json.dumps(row),'video-read')
                    self.assertEqual(server.requests,1)
                    return result
                evidence.call('model_http_cli',invoke,lambda _: {'result_category':'injected_failure_verified','result_count':1},
                              injection_point='owned_model_response')
            def verify():
                self.assertEqual(len(evidence.calls),7)
                faults=[row for row in evidence.collector.observations if row['signals']]
                self.assertEqual(len(faults),7)
                for row in faults:self.assertEqual(row['identities']['job_id'],'owned-host')
                return {'matched_count':7,'expected_count':7}
            for check in ('dedicated_tools_first','no_duplicate_side_effects','original_identity_preserved'):
                evidence.assertion(check,verify)

    def test_real_cli_parse_failures_keep_private_evidence(self):
        original_run = process.run
        with tempfile.TemporaryDirectory() as folder, patch.object(failure_diagnostics,'DATA',Path(folder)), \
                DirectToolEvidence(self._testMethodName, {'job_id':'owned-cli'}) as evidence:
            for raw,phase in [(b'{','json'),(b'\xff','utf8'),(b'[]','root'),(b'{"ok":"PRIVATE"}','ok')]:
                def invoke():
                    def execute(arguments,**kwargs):
                        return original_run([sys.executable,'-c','import sys;sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))',raw.hex()],**kwargs)
                    with patch.object(business.process,'run',side_effect=execute), self.assertRaises(OperationError) as raised:
                        business._run_cli(['plan-init'],Path(folder))
                    self.assertEqual(raised.exception.failure.code,'cli_invalid_response')
                    row=json.loads(Path(folder,'diagnostics/cli-failures.jsonl').read_text().splitlines()[-1])
                    self.assertEqual(row['diagnostic']['parse_phase'],phase)
                    self.assertTrue(row['diagnostic']['exception_chain'])
                    self.assertNotIn('PRIVATE',json.dumps(row))
                    return row
                evidence.call('actual_cli_parse',invoke,lambda _: {'result_category':'parse_failure_verified','result_count':1})
            def verify():
                self.assertEqual(len(evidence.calls),4)
                rows=Path(folder,'diagnostics/cli-failures.jsonl').read_text().splitlines()
                self.assertEqual(len(rows),4)
                for row in rows:self.assertEqual(json.loads(row)['job_id'],'owned-cli')
                return {'matched_count':4,'expected_count':4}
            for check in ('dedicated_tools_first','no_duplicate_side_effects','original_identity_preserved'):
                evidence.assertion(check,verify)

    def test_gateway_silent_parse_failures_are_distinct_from_missing_terminal(self):
        spec=importlib.util.spec_from_file_location('diagnostic_gateway',ROOT/'model-gateway/main.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        usage=module.StreamUsage()
        usage.feed(b'data: {PRIVATE}\n\n')
        self.assertEqual(usage.diagnostic['parse_phase'],'json')
        self.assertEqual(usage.parse_failures,1)
        usage.feed(b'data: []\n\n')
        self.assertEqual(usage.parse_failures,2)
        self.assertEqual(usage.diagnostic['parse_phase'],'json')
        self.assertIsNone(usage.charged())
        usage.feed(b'data: {"type":"message_stop","usage":{"input_tokens":2}}\n\n')
        self.assertTrue(usage.terminal); self.assertEqual(usage.charged(),2)
        self.assertNotIn('PRIVATE',json.dumps(usage.diagnostic))

    def test_storage_and_dns_diagnostics_preserve_codes_without_payloads(self):
        import socket
        from time import monotonic
        from botocore.exceptions import ClientError
        from shared import objects, transfers
        error=ClientError({'Error':{'Code':'AccessDenied','Message':'PRIVATE_BODY'},
                           'ResponseMetadata':{'HTTPStatusCode':403}},'GetObject')
        with patch.object(objects.obs,'event') as logged, self.assertRaises(OperationError) as caught:
            with objects.storage_access('storage_read'):
                raise error
        self.assertEqual(caught.exception.failure.code,'storage_access_denied')
        self.assertEqual(logged.call_args.kwargs['storage_code'],'AccessDenied')
        self.assertEqual(logged.call_args.kwargs['http_status'],403)
        self.assertNotIn('PRIVATE',str(logged.call_args))
        with patch.object(transfers.socket,'getaddrinfo',side_effect=socket.gaierror(-2,'PRIVATE_URL')), \
                patch.object(telemetry,'event') as logged, self.assertRaises(OperationError) as caught:
            with transfers.connection('https://owned.invalid/?token=PRIVATE_TOKEN',monotonic()+2):
                self.fail('DNS failure must not connect')
        self.assertEqual(caught.exception.failure.code,'transfer_connection_failed')
        self.assertIsInstance(caught.exception.__cause__,socket.gaierror)
        self.assertEqual(logged.call_args.kwargs['transport_phase'],'dns')
        self.assertEqual(logged.call_args.kwargs['exception_chain'][0]['errno'],-2)
        self.assertNotIn('PRIVATE',str(logged.call_args))

    def test_control_child_failure_does_not_expose_credentials_or_stderr(self):
        from shared import sandbox_control
        original_run=process.run
        for code, output, phase in ((7,b'PRIVATE_STDOUT','control_process'),(0,b'{','json')):
            def execute(arguments,**kwargs):
                return original_run([sys.executable,'-c',
                    'import sys;sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]));sys.stderr.write("PRIVATE_STDERR");sys.exit(int(sys.argv[2]))',
                    output.hex(),str(code)],**kwargs)
            with patch.object(sandbox_control.process,'run',side_effect=execute), \
                    patch.object(telemetry,'event') as logged, self.assertRaises((RuntimeError,ValueError)):
                sandbox_control.control('list',{},options={'key':'PRIVATE_CREDENTIAL'})
            self.assertEqual(logged.call_args.kwargs['diagnostic']['parse_phase'],phase)
            self.assertEqual(logged.call_args.kwargs['exit_code'],code)
            self.assertNotIn('PRIVATE',str(logged.call_args))

    def test_gateway_holds_terminal_until_original_settlement(self):
        import asyncio
        from unittest.mock import AsyncMock
        spec = importlib.util.spec_from_file_location('gateway_completion', ROOT/'model-gateway/main.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        async def exercise(sse, committed):
            prefix = b'data: {"type":"response.complet' if sse else b'{"usage":'
            suffix = b'ed","response":{"usage":{"total_tokens":8}}}\r\n\r\n' if sse else b'{"total_tokens":8}}'
            tail = b'data: [DONE]\n\n' if sse else b''

            class Response:
                status_code = 200
                headers = {'content-type':'text/event-stream' if sse else 'application/json'}

                async def aiter_bytes(self):
                    for part in (prefix, suffix, tail):
                        yield part

            stream = module.ModelStream(Response(), None, 'original', asyncio.get_running_loop().time()+2)
            finish = AsyncMock(return_value=committed)
            output = bytearray()

            async def send(message):
                output.extend(message.get('body',b''))
                if len(output) > (len(prefix) if sse else 0):
                    self.assertTrue(committed)
                    finish.assert_awaited_once()

            with patch.object(module,'complete',new=finish):
                await stream({'type':'http','asgi':{'spec_version':'2.4'}}, None, send)
            finish.assert_awaited_once_with(stream.upstream,None,'original',state='completed',actual=8,code=None)
            self.assertEqual(output, prefix+suffix+tail if committed else prefix if sse else b'')

        for sse in (True,False):
            for committed in (True,False):
                with self.subTest(sse=sse,committed=committed):
                    asyncio.run(exercise(sse,committed))

    def test_gateway_diagnostic_sink_failure_cannot_skip_settlement(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        spec=importlib.util.spec_from_file_location('diagnostic_gateway_sink',ROOT/'model-gateway/main.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        async def invoke():
            response=SimpleNamespace(status_code=200,headers={'content-type':'application/json'})
            stream=module.ModelStream(response,None,'original-request',asyncio.get_running_loop().time()+1)
            with patch.object(module.StreamingResponse,'__call__',new=AsyncMock()), \
                    patch.object(module,'complete',new=AsyncMock()) as finish, \
                    patch.object(module.obs,'event',side_effect=OSError('log unavailable')):
                await stream({},None,None)
            finish.assert_awaited_once()
            self.assertEqual(finish.call_args.args[2],'original-request')
            self.assertEqual(finish.call_args.kwargs['state'],'unknown')
        asyncio.run(invoke())

    def test_corrupt_local_cache_reports_reason_and_still_recovers(self):
        from shared import material_cache
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(material_cache,'cache_root',return_value=Path(folder)), \
                patch.object(telemetry,'event') as logged:
            material_cache.path().write_bytes(b'PRIVATE_CORRUPT_DATABASE')
            material_cache.initialize()
            event=next(call for call in logged.call_args_list if call.args==('material.cache_database_recovery',))
            self.assertEqual(event.kwargs['exception_chain'][0]['sqlite_code'],26)
            self.assertNotIn('PRIVATE',str(event))
            with material_cache.connect() as state:
                self.assertEqual(state.execute('PRAGMA quick_check').fetchone()[0],'ok')
            self.assertEqual(len(list(Path(folder).glob('cache-state.corrupt-*'))),1)


if __name__ == '__main__':
    unittest.main()
