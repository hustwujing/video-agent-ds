"""Real owner subprocess faults and bounded private diagnostic storage."""
import hashlib
import json
from diagnostic_capture import DiagnosticTrace
from shared import telemetry
import fcntl
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import time
from unittest.mock import patch

from shared import business
from shared.errors import OperationError
from shared.settings import DATA, ROOT


def write_records(directory, worker, trace_id):
    with telemetry.bind(trace_id=trace_id):
        write_owned_records(directory, worker)


def write_owned_records(directory, worker):
    from shared import failure_diagnostics as evidence
    evidence.DATA=Path(directory)
    for index in range(12):
        result=subprocess.CompletedProcess([],1,b'',b'')
        if not evidence.record('reference-analyze',result,{'error':{'type':'RuntimeError','message':f'{worker}:{index}'}}):
            raise RuntimeError('Bounded concurrent evidence was not saved')


class CLIFailureEvidence(DiagnosticTrace, unittest.TestCase):
    def bound_calls(self):
        ends = [row for row in self.trace.collector.observations if row['event']=='tool.end']
        self.assertEqual(len(ends),len(self.trace.calls))
        return [row['identities']['execution_id'] for row in ends]

    def run_cli(self, args, workspace):
        self.checked('owner.cli', lambda: business._run_cli(args,workspace,timeout=20),
                     lambda _: self.fail('Expected a real CLI failure'))

    def record(self, result, value):
        from shared import failure_diagnostics
        return self.checked('diagnostics.record',lambda: failure_diagnostics.record(
            'video-read', result, value),int)

    def test_runtime_failure_survives_info_without_public_detail(self):
        original = business.process.run
        received = []
        for message in ('upstream detail HTTP 418', 'decoder rejected malformed header'):
            with self.subTest(message=message), tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory:
                root=Path(directory); workspace=root/('a'*32); workspace.mkdir(); library=root/'library'; library.mkdir()
                # Keep the real owner_exec boundary and CLI exception handler;
                # replace only the external analysis call with a deterministic fault.
                code='from core import cli\ndef fail(**kwargs): raise RuntimeError('+repr(message)+')\ncli.analyze_confirmed_reference=fail\ncli.main()'
                def child(argv, **kwargs):
                    launch=[*argv[:4],'-c',code,*argv[6:]]
                    return original(launch, **kwargs)
                with patch.object(business,'current',return_value=library), patch.object(business.process,'run',side_effect=child), \
                        patch.dict(os.environ,{'XIAOBAI_LOG_LEVEL':'INFO'}):
                    # New storage module is patched only after it exists, keeping
                    # this regression runnable against the unmodified implementation.
                    try:
                        from shared import failure_diagnostics
                    except ImportError:
                        failure_diagnostics=None
                    target=patch.object(failure_diagnostics,'DATA',root) if failure_diagnostics else patch.object(business,'DATA',root)
                    with target, self.assertRaises(OperationError) as caught:
                        self.run_cli(['reference-analyze','--ref-id','owned-ref','--user-confirmed'],workspace)
                self.assertEqual(caught.exception.failure.code,'cli_execution_failed')
                self.assertNotIn(message,caught.exception.failure.message)
                journal=root/'diagnostics/cli-failures.jsonl'
                self.assertTrue(journal.exists(),'INFO failure discarded its exception evidence')
                rows=[json.loads(line) for line in journal.read_text().splitlines()]
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]['error']['message'],message)
                self.assertEqual(rows[0]['error']['type'],'RuntimeError')
                self.assertTrue(rows[0]['error']['frames'])
                self.assertNotIn('stderr',rows[0])
                self.assertNotIn('stdout',rows[0])
                self.assertEqual(rows[0]['operation'],'reference-analyze')
                received.extend(rows)
        self.verify_trace(['owner.cli']*2, [row['trace_id'] for row in received],
                          [row['error']['message'] for row in received],2)

    def test_multiprocess_writers_keep_complete_distinct_records(self):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory:
            context=multiprocessing.get_context('spawn')
            children=[context.Process(target=write_records,args=(directory,index,self.trace_id)) for index in range(4)]
            def run_writers():
                started = []
                try:
                    for child in children:
                        child.start()
                        started.append(child)
                    for child in started:
                        child.join(15)
                        self.assertEqual(child.exitcode,0)
                    return [child.pid for child in started]
                finally:
                    for child in started:
                        if child.is_alive():
                            child.kill()
                            child.join(2)
            pids = self.checked('diagnostics.concurrent_writers',run_writers,len)
            self.assertEqual(len(set(pids)),4)
            journal=Path(directory)/'diagnostics/cli-failures.jsonl'
            rows=[json.loads(line) for line in journal.read_text().splitlines()]
            self.assertEqual(len({row['error']['message'] for row in rows}),48)
            self.assertEqual(journal.stat().st_mode & 0o777,0o600)
            self.assertEqual({row['error']['message'] for row in rows},
                             {f'{worker}:{index}' for worker in range(4) for index in range(12)})
            self.verify_trace(['diagnostics.concurrent_writers'],[row['trace_id'] for row in rows],
                              [row['error']['message'] for row in rows],48)

    def test_rotation_scrubbing_and_streams_remain_bounded(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)), \
                patch.object(evidence,'MAX_BYTES',4096):
            result=subprocess.CompletedProcess([],1,b'PRIVATE MODEL OUTPUT',b'PRIVATE USER INPUT')
            def rotate():
                saved = []
                for index in range(40):
                    value = {'error':{'type':'RuntimeError','message':
                        f'{index} api_key=secret-value https://example.invalid/a?token=private '+'bounded'*80}}
                    self.assertTrue(evidence.record('video-read',result,value))
                    saved.append(index)
                return saved
            with patch.object(evidence.obs,'event',wraps=evidence.obs.event) as events:
                self.checked('diagnostics.rotate',rotate,len)
            files=list((Path(directory)/'diagnostics').glob('*.jsonl*'))
            journals=[p for p in files if not p.name.endswith('.lock')]
            self.assertLessEqual(len(journals),3)
            self.assertLessEqual(sum(p.stat().st_size for p in journals),3*4096)
            text=''.join(p.read_text() for p in journals)
            for secret in ('secret-value','token=private','PRIVATE MODEL OUTPUT','PRIVATE USER INPUT'):
                self.assertNotIn(secret,text)
            rows = [json.loads(line) for p in journals for line in p.read_bytes().splitlines()]
            self.assertEqual(len(journals),3)
            self.assertLess(len(rows),40)
            self.assertEqual(len({row['error']['message'] for row in rows}),len(rows))
            receipts = [call.kwargs['evidence_sha256'] for call in events.call_args_list
                        if call.args[0]=='cli.failure_evidence.saved']
            for p in journals:
                for line in p.read_bytes().splitlines(keepends=True):
                    self.assertIn(hashlib.sha256(line).hexdigest(),receipts)
            self.verify_trace(['diagnostics.rotate'],[row['trace_id'] for row in rows],receipts,40)

    def test_unavailable_sink_does_not_change_public_failure(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory:
            root=Path(directory);workspace=root/('b'*32);workspace.mkdir();library=root/'library';library.mkdir()
            (root/'diagnostics').symlink_to(library,target_is_directory=True)
            with patch.object(evidence,'DATA',root), patch.object(business,'current',return_value=library), \
                    patch.object(evidence.obs,'event',wraps=evidence.obs.event) as event, self.assertRaises(OperationError) as caught:
                self.run_cli(['reference-discover','--run-id','private-value'],workspace)
            self.assertEqual(caught.exception.failure.code,'cli_arguments_invalid')
            self.assertNotIn('private-value',caught.exception.failure.message)
            self.assertFalse(list(library.iterdir()))
            self.assertTrue(any(call.args[0]=='cli.failure_evidence.failed' for call in event.call_args_list))
            with patch.object(evidence,'DATA',root),patch.object(evidence.obs,'event',side_effect=OSError('log unavailable')):
                self.assertFalse(self.record(subprocess.CompletedProcess([],1,b'',b''),None))
            self.assertEqual(sum(c.args[0]=='cli.failure_evidence.failed' for c in event.call_args_list),1)
            self.verify_trace(['owner.cli','diagnostics.record'],self.bound_calls(),list(library.iterdir()),0)

    def test_lock_deadline_and_symlink_file_refusal(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)):
            root=Path(directory);sink=root/'diagnostics';sink.mkdir(mode=0o700)
            lock=sink/(evidence.NAME+'.lock');lock.touch(mode=0o600)
            result=subprocess.CompletedProcess([],1,b'',b'')
            with lock.open('r+') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                started=time.monotonic()
                self.assertFalse(self.record(result,{'error':{'message':'fault'}}))
                self.assertLess(time.monotonic()-started,0.5)
            target=root/'keep';target.write_text('preserve');(sink/evidence.NAME).symlink_to(target)
            self.assertFalse(self.record(result,{'error':{'message':'fault'}}))
            self.assertEqual(target.read_text(),'preserve')
            self.verify_trace(['diagnostics.record']*2,self.bound_calls(),
                              [p for p in sink.iterdir() if not p.is_symlink() and p!=lock],0)

    def test_oversized_exception_and_invalid_output_keep_only_safe_evidence(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)):
            result=subprocess.CompletedProcess([],1,b'PRIVATE INVALID OUTPUT'*10000,b'PRIVATE STDERR'*10000)
            self.assertTrue(self.record(result,{'error':{'message':'错\x00'*100000}}))
            self.assertTrue(self.record(result,None))
            raw=(Path(directory)/'diagnostics'/evidence.NAME).read_bytes()
            rows=[json.loads(line) for line in raw.splitlines()]
            self.assertLessEqual(max(map(len,raw.splitlines())),evidence.MAX_RECORD_BYTES)
            self.assertEqual(rows[1]['error'],{})
            self.assertEqual(rows[1]['stdout_bytes'],len(result.stdout))
            self.assertNotIn(b'PRIVATE',raw)
            self.assertEqual(rows[1]['stdout_sha256'],hashlib.sha256(result.stdout).hexdigest())
            self.verify_trace(['diagnostics.record']*2,[row['trace_id'] for row in rows],
                              [bool(row['error']) for row in rows],2)


if __name__=='__main__':
    unittest.main(verbosity=2)
