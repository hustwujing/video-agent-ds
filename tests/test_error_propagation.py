"""Cross-process diagnostics carry facts, never free-form child output."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.real_machine_acceptance import ProcessCollector
from shared import error_diagnostics as diagnostics, material_indexer, sandbox_issues
from shared.material_export_worker import observe_stage


class ErrorPropagation(unittest.TestCase):
    def observe(self, *records):
        collector = ProcessCollector()
        collector.add_source('process_output')
        for record in records:
            collector.feed('process_output', (json.dumps(record)+'\n').encode())
        collector.finish_source('process_output')
        rows = collector.report()['observations']
        self.assertNotIn('PRIVATE', json.dumps(rows))
        return rows

    def test_export_retains_attempt_and_nested_cause_without_child_identity(self):
        try:
            try:
                raise PermissionError(13,'PRIVATE')
            except OSError as cause:
                raise RuntimeError('PRIVATE') from cause
        except RuntimeError as error:
            detail = diagnostics.boundary_error(error)
        self.assertEqual(detail,dict(exception_type='RuntimeError',cause_type='PermissionError',errno=13))
        job = dict(lease='PRIVATE',job_key='original')
        with patch('shared.telemetry.event') as emit:
            observe_stage(job,'pack','failed',dict(detail,job_id='PRIVATE',http_status=True,returncode=-999))
        name, = emit.call_args.args
        row, = self.observe(dict(event=name,**emit.call_args.kwargs))
        self.assertEqual(row['identities']['job_id'],'original')
        self.assertEqual(len(row['identities']['call_id']),32)
        self.assertIn('failed_or_unknown_outcome',row['signals'])
        self.assertEqual(row['boundary'], detail)
        self.assertEqual(diagnostics.boundary_detail(dict(exception_type=[],http_status=999,errno=False)), {})

    def test_transport_error_and_deferral_keep_safe_types_without_exception_text(self):
        error = dict(event='sandbox.step.failed', error_code='sandbox_connection_failed',
                     error_phase='sandbox_connection', error_type='WriteError')
        chain = [dict(type='OperationError'),dict(type='WriteError',sites=['PRIVATE']),
                 dict(type='SSLEOFError',errno=8,body='PRIVATE')]
        direct, deferred, invalid = self.observe(error, dict(error, event='job.deferred', exception_chain=chain),
            dict(error,error_type='PRIVATE',exception_chain=[True],boundary={'exception_type':'PRIVATE'}))
        self.assertEqual(direct['boundary'],dict(exception_type='WriteError'))
        self.assertEqual(deferred['boundary'],dict(exception_type='WriteError',cause_type='SSLEOFError',errno=8))
        self.assertNotIn('boundary',invalid)
        self.assertEqual(diagnostics.observed_boundary(dict(error,boundary=dict(exception_type='RuntimeError'))),
                         dict(exception_type='RuntimeError'))

    def test_training_invalid_spool_retains_sqlite_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root/'PRIVATE'
            db.write_bytes(b'not a database')
            output = root/'model'
            result = subprocess.run([sys.executable,'-m','shared.catalog_training',str(os.getpid()),str(db),str(output)],
                                    capture_output=True,timeout=15)
            self.assertEqual(result.returncode,1)
            self.assertFalse(output.exists())
            self.assertNotIn(b'PRIVATE',result.stdout+result.stderr)
            self.assertEqual(material_indexer.training_failure(result.stdout)['exception_type'],'DatabaseError')
        for bad in (b'PRIVATE',None,b'x'*2049,b'[]',b'{"boundary":{"exception_type":"PRIVATE"}}'):
            self.assertEqual(material_indexer.training_failure(bad),{})

    def test_collector_preserves_only_failed_call_and_validated_runner(self):
        detail = dict(code='script_python_error', exception_type='AssertionError', line=13,
                      metric='nb_read_frames',expected='48',actual='95')
        tool = dict(event='tool.end',call_id='original',outcome='failed',exit_code=1,
                    script_failure=dict(detail,call_id='PRIVATE',text='PRIVATE'))
        runner = sandbox_issues.runner_error('collection', OSError(28,'PRIVATE'))
        failed, done, receipt = self.observe(tool,dict(tool,call_id='later',outcome='completed',exit_code=0),
            dict(event='sandbox.agent_failed',error_code='sandbox_agent_failed',runner_failure=dict(runner,text='PRIVATE')))
        self.assertEqual(failed['script_failure'],detail)
        self.assertEqual(failed['identities']['call_id'],'original')
        self.assertEqual(failed['data']['exit_code'],1)
        self.assertNotIn('script_failure',done)
        self.assertEqual(receipt['runner_failure'],dict(step='collection',exception_type='OSError',errno=28))
        self.assertFalse(sandbox_issues.runner_failure(dict(step='PRIVATE')))
        self.assertEqual(sandbox_issues.runner_failure(dict(step='inputs',exception_type={},errno=True)),
                         dict(step='inputs',exception_type='OtherError'))
