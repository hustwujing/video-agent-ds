"""Owned storage/process tests, including a real stalled HTTP dependency."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from functools import wraps
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from shared import discovery_staging as staging
from shared.errors import Cancelled, OperationError
from shared.objects import ObjectStore
from shared.runtime_config import value
from shared.settings import ROOT
from shared import db
from scripts.real_machine_hooks import DirectToolEvidence
from v6_generation_process_evidence import failure


def stage_failure(error):
    if isinstance(error, ValueError) and '4 MiB' in str(error):
        return {'error_code':'index_too_large', 'error_phase':'input_validation',
                'reason':'index_size_limit', 'data':{'result_count':0}}
    return failure(error)


def tracked_stage(method):
    @wraps(method)
    def run(case):
        with DirectToolEvidence(method.__name__, {'execution_id':db.ident()}) as evidence:
            original = case.workspace.stat()
            case.head_paths = []
            case.observed = evidence
            case.addCleanup(delattr, case, 'observed')
            method(case)

            def route():
                names = [item['name'] for item in evidence.calls]
                case.assertEqual(names.count('discovery.stage'), 1)
                return {'matched_count':len(names)}
            def no_duplicates():
                case.assertLessEqual(len(case.head_paths), 1)
                case.assertFalse((case.workspace/'.discovery-stage.json').exists())
                return {'submit_count':len(case.head_paths)}
            def identity():
                case.assertTrue(os.path.samestat(original, case.workspace.stat()))
                for path in case.head_paths:
                    case.assertTrue(path.endswith('a'*64))
                return {'matched_count':len(case.head_paths), 'resource_count':1}
            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('no_duplicate_side_effects', no_duplicates)
            evidence.assertion('original_identity_preserved', identity)
    return run


class DiscoveryStaging(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT/'.data/tmp'); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.workspace = self.root/'work'; self.workspace.mkdir()
        self.job = {'processing_started_at':time.time()*1000}

    def stage(self, job, args, workspace, store, manifest, check=None):
        self.assertEqual(workspace, self.workspace)
        self.observed.call('discovery.stage', lambda:staging.stage(job,args,workspace,store,manifest,check=check),
                           lambda _:{'result_category':'staged','resource_count':len(manifest)},
                           failure=stage_failure, injection_point=self._testMethodName)

    @tracked_stage
    def test_only_index_and_explicit_exclusion_are_restored_by_real_process(self):
        with patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':'', 'XIAOBAI_BOS_BUCKET':''}):
            store = ObjectStore(); store.local = self.root/'objects'
            index = self.root/'index.json'; index.write_text('{}')
            image = self.root/'image.bin'; image.write_bytes(b'owned-image-bytes')
            name = 'runs/_research/cache/char_preview_123456789abc.png'
            manifest = {staging.INDEX:store.put(index), name:store.put(image),
                        'runs/old/run_state.json':{'sha256':'a'*64,'size':32},
                        'runs/_research/old.json':{'sha256':'b'*64,'size':32}}
            self.stage(self.job, {'exclude_tokens':['research_img:123456789abc']}, self.workspace, store, manifest)
        self.assertEqual((self.workspace/staging.INDEX).read_text(), '{}')
        self.assertEqual((self.workspace/name).read_bytes(),image.read_bytes())
        self.assertFalse((self.workspace/'runs/old').exists())
        self.assertFalse((self.workspace/'.discovery-stage.json').exists())
        self.assertEqual(len(manifest),4, 'Historical authority must remain intact')

    @tracked_stage
    def test_expired_job_and_oversize_index_fail_before_storage(self):
        with patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':''}): store = ObjectStore()
        with self.assertRaises(OperationError) as caught:
            self.stage({'processing_started_at':0},{},self.workspace,store,{})
        self.assertEqual(caught.exception.failure.code,'discovery_timeout')
        with self.assertRaisesRegex(ValueError,'4 MiB'):
            manifest = {staging.INDEX:{'size':staging.MAX_INDEX_BYTES+1}}
            self.observed.call('discovery.selected', lambda:staging.selected(manifest, {}),
                               lambda result:{'result_category':'selected','result_count':len(result)},
                               failure=stage_failure, injection_point=self._testMethodName)
        self.assertFalse(list(self.workspace.iterdir()))

    def stalled(self, *, cancelled):
        entered, release = Event(), Event()
        paths = self.head_paths
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_HEAD(self):
                if len(paths) < 2:
                    paths.append(self.path)
                entered.set()
                release.wait(5)
                try: self.send_response(503); self.end_headers()
                except (BrokenPipeError,ConnectionResetError): pass
        server = ThreadingHTTPServer(('127.0.0.1',0),Handler); server.daemon_threads=True
        thread = Thread(target=server.serve_forever,daemon=True);thread.start()
        env = {'XIAOBAI_S3_BUCKET':'owned', 'XIAOBAI_S3_ENDPOINT':f'http://127.0.0.1:{server.server_port}',
               'AWS_ACCESS_KEY_ID':'owned','AWS_SECRET_ACCESS_KEY':'owned','AWS_DEFAULT_REGION':'us-east-1'}
        try:
            with patch.dict(os.environ,env):
                store=ObjectStore()
                # Both normal execution and a recovered job share the first start.
                self.job['processing_started_at']=(time.time()-value('DISCOVERY_TIMEOUT_SECONDS')+(4 if cancelled else 1))*1000
                def check():
                    if cancelled and entered.is_set(): raise Cancelled()
                started=time.monotonic()
                with self.assertRaises(Cancelled if cancelled else OperationError) as caught:
                    self.stage(self.job,{},self.workspace,store,
                                  {staging.INDEX:{'sha256':'a'*64,'size':2}},check=check)
                self.assertTrue(entered.is_set(), 'Test did not reach actual stalled HTTP')
                self.assertLess(time.monotonic()-started,2.5)
                if not cancelled:self.assertEqual(caught.exception.failure.code,'discovery_timeout')
                self.assertFalse((self.workspace/'.discovery-stage.json').exists())
        finally:
            release.set();server.shutdown();server.server_close();thread.join(timeout=2)

    @tracked_stage
    def test_stalled_object_request_cannot_outlive_job_deadline(self): self.stalled(cancelled=False)

    @tracked_stage
    def test_cancel_kills_stalled_staging_process(self): self.stalled(cancelled=True)


if __name__ == '__main__': unittest.main(verbosity=2)
