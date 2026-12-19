"""Run state boundaries through the real shared reader, compiler and executor."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from shared import run_state, workspace, generation_scope
from shared.errors import OperationError


class StateBounds(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'runs/film/run_state.json'
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.root / 'runs'))
        self.enterContext(patch.dict(os.environ, XIAOBAI_STORYBOARD_REVISION_STATE_BYTES='1048576'))
        self.state = orchestrator.init_run_plan(blueprint_id='free_create',run_id='film',
            script_shots=[{'shot_id':'a','duration_sec':8,'visual_action':'走路',
                           'dialogue_mode':'none','enable_audio':False}],_persist=False)
        orchestrator.save_run_state(self.state)

    def test_oversize_rejected_before_decode_in_both_readers(self):
        with self.path.open('wb') as stream:
            stream.truncate(run_state.HARD_BYTES + 1)
        with patch.object(run_state.json, 'loads', side_effect=AssertionError('decoded')):
            for read in (lambda: workspace.read_state(self.root, 'film'), lambda: orchestrator.load_run_state('film')):
                with self.assertRaises(OperationError) as error:
                    read()
                self.assertEqual(error.exception.failure.code, 'run_state_limit')

    def test_small_dense_body_refused_before_decode(self):
        self.path.write_bytes(b'{"takes":[' + b'{},' * 300000 + b'{}]}')
        with patch.object(run_state.json, 'loads', side_effect=AssertionError('decoded')):
            with self.assertRaises(OperationError):
                workspace.read_state(self.root, 'film')

    def test_partial_write_and_oversize_leave_identical_history(self):
        before = self.path.read_bytes()
        with self.assertRaises(OperationError):
            orchestrator.save_run_state(dict(self.state, history='旧' * 400000))
        with patch.object(run_state.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                orchestrator.save_run_state(dict(self.state, history='更新'))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob('.*.tmp')), [])

    def test_lowered_limit_can_clear_execution_without_dropping_old_takes(self):
        takes = [{'version':i,'prompt':'影'*2000} for i in range(200)]
        self.state['video_shots'][0]['takes'] = takes
        with patch.dict(os.environ, XIAOBAI_STORYBOARD_REVISION_STATE_BYTES='2097152'):
            orchestrator.save_run_state(dict(self.state, generation_execution={'job_id':'original'}))
        generation_scope.clear_execution(self.root,'film')
        restored = orchestrator.load_run_state('film')
        self.assertNotIn('generation_execution',restored)
        self.assertEqual(restored['video_shots'][0]['takes'],takes)

    def test_dense_history_reserves_space_for_receipts_before_approval(self):
        with patch.dict(os.environ, XIAOBAI_STORYBOARD_REVISION_STATE_BYTES='8388608'):
            orchestrator.save_run_state(dict(self.state, history=[0] * (run_state.MAX_MARKERS - 5000)))
            orchestrator.authorize_run_generation('film','batch',['a'])
            with self.assertRaises(OperationError) as error:
                executor.run_generation('film','batch',['a'],dry_run=True)
            self.assertEqual(error.exception.failure.code, 'generation_state_capacity')

    def test_full_history_stops_quote_and_paid_work_before_project_or_upload(self):
        orchestrator.save_run_state(dict(self.state, history='x'*990000))
        orchestrator.authorize_run_generation('film','batch',['a'])
        before = self.path.read_bytes()
        with patch.object(executor,'create_updream_project') as create, patch.object(executor,'preprocess_run_media') as prep, patch.object(executor,'_submit_media') as submit:
            for dry in (True,False):
                with self.assertRaises(OperationError) as error:
                    executor.run_generation('film','batch',['a'],dry_run=dry, auto_create_project=True)
                self.assertEqual(error.exception.failure.code,'generation_state_capacity')
            create.assert_not_called()
            prep.assert_not_called()
            submit.assert_not_called()
        self.assertEqual(before,self.path.read_bytes())
