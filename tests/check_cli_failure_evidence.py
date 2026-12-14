"""Real owner subprocess faults and bounded private diagnostic storage."""
import json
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


def write_records(directory, worker):
    from shared import failure_diagnostics as evidence
    evidence.DATA=Path(directory)
    for index in range(12):
        result=subprocess.CompletedProcess([],1,b'',b'')
        if not evidence.record('reference-analyze',result,{'error':{'type':'RuntimeError','message':f'{worker}:{index}'}}):
            raise RuntimeError('Bounded concurrent evidence was not saved')


class CLIFailureEvidence(unittest.TestCase):
    def test_runtime_failure_survives_info_without_public_detail(self):
        original = business.process.run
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
                        business._run_cli(['reference-analyze','--ref-id','owned-ref','--user-confirmed'],workspace,timeout=20)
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

    def test_multiprocess_writers_keep_complete_distinct_records(self):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory:
            context=multiprocessing.get_context('spawn')
            children=[context.Process(target=write_records,args=(directory,index)) for index in range(4)]
            for child in children:child.start()
            for child in children:
                child.join(15)
                if child.is_alive():child.kill();child.join();self.fail('Writer did not finish')
                self.assertEqual(child.exitcode,0)
            journal=Path(directory)/'diagnostics/cli-failures.jsonl'
            rows=[json.loads(line) for line in journal.read_text().splitlines()]
            self.assertEqual(len({row['error']['message'] for row in rows}),48)
            self.assertEqual(journal.stat().st_mode & 0o777,0o600)

    def test_rotation_scrubbing_and_streams_remain_bounded(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)), \
                patch.object(evidence,'MAX_BYTES',4096):
            result=subprocess.CompletedProcess([],1,b'PRIVATE MODEL OUTPUT',b'PRIVATE USER INPUT')
            for index in range(40):
                self.assertTrue(evidence.record('video-read',result,{'error':{'type':'RuntimeError',
                    'message':f'{index} api_key=secret-value https://example.invalid/a?token=private '+'bounded'*80}}))
            files=list((Path(directory)/'diagnostics').glob('*.jsonl*'))
            journals=[p for p in files if not p.name.endswith('.lock')]
            self.assertLessEqual(len(journals),3)
            self.assertLessEqual(sum(p.stat().st_size for p in journals),3*4096)
            text=''.join(p.read_text() for p in journals)
            for secret in ('secret-value','token=private','PRIVATE MODEL OUTPUT','PRIVATE USER INPUT'):
                self.assertNotIn(secret,text)
            for p in journals:
                for line in p.read_text().splitlines():json.loads(line)

    def test_unavailable_sink_does_not_change_public_failure(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory:
            root=Path(directory);workspace=root/('b'*32);workspace.mkdir();library=root/'library';library.mkdir()
            (root/'diagnostics').symlink_to(library,target_is_directory=True)
            with patch.object(evidence,'DATA',root), patch.object(business,'current',return_value=library), \
                    patch.object(evidence.obs,'event') as event, self.assertRaises(OperationError) as caught:
                business._run_cli(['reference-discover','--run-id','private-value'],workspace,timeout=20)
            self.assertEqual(caught.exception.failure.code,'cli_arguments_invalid')
            self.assertNotIn('private-value',caught.exception.failure.message)
            self.assertFalse(list(library.iterdir()))
            self.assertTrue(any(call.args[0]=='cli.failure_evidence.failed' for call in event.call_args_list))
            with patch.object(evidence,'DATA',root),patch.object(evidence.obs,'event',side_effect=OSError('log unavailable')):
                self.assertFalse(evidence.record('video-read',subprocess.CompletedProcess([],1,b'',b''),None))

    def test_lock_deadline_and_symlink_file_refusal(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)):
            root=Path(directory);sink=root/'diagnostics';sink.mkdir(mode=0o700)
            lock=sink/(evidence.NAME+'.lock');lock.touch(mode=0o600)
            result=subprocess.CompletedProcess([],1,b'',b'')
            with lock.open('r+') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                started=time.monotonic()
                self.assertFalse(evidence.record('video-read',result,{'error':{'message':'fault'}}))
                self.assertLess(time.monotonic()-started,0.5)
            target=root/'keep';target.write_text('preserve');(sink/evidence.NAME).symlink_to(target)
            self.assertFalse(evidence.record('video-read',result,{'error':{'message':'fault'}}))
            self.assertEqual(target.read_text(),'preserve')

    def test_oversized_exception_and_invalid_output_keep_only_safe_evidence(self):
        from shared import failure_diagnostics as evidence
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as directory, patch.object(evidence,'DATA',Path(directory)):
            result=subprocess.CompletedProcess([],1,b'PRIVATE INVALID OUTPUT'*10000,b'PRIVATE STDERR'*10000)
            self.assertTrue(evidence.record('video-read',result,{'error':{'message':'错\x00'*100000}}))
            self.assertTrue(evidence.record('video-read',result,None))
            raw=(Path(directory)/'diagnostics'/evidence.NAME).read_bytes()
            rows=[json.loads(line) for line in raw.splitlines()]
            self.assertLessEqual(max(map(len,raw.splitlines())),evidence.MAX_RECORD_BYTES)
            self.assertEqual(rows[1]['error'],{})
            self.assertEqual(rows[1]['stdout_bytes'],len(result.stdout))
            self.assertNotIn(b'PRIVATE',raw)


if __name__=='__main__':
    unittest.main(verbosity=2)
