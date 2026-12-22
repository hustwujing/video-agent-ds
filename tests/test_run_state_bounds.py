"""Run state boundaries through the real shared reader, compiler and direct admission."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import orchestrator
from shared import direct_takes, run_state, workspace, generation_scope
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
            data = dict(self.state, history=[])
            _, markers = run_state.measure(data, run_state.HARD_BYTES)
            data['history'] = [0] * (run_state.MAX_MARKERS - markers)
            orchestrator.save_run_state(data)
            before = self.path.read_bytes()
            with self.assertRaisesRegex(ValueError, '归档空间'):
                direct_takes.reserve(orchestrator.load_run_state('film'), {}, ('a',))
            self.assertEqual(before, self.path.read_bytes())

    def test_full_history_stops_direct_quote_before_paid_work(self):
        data = dict(self.state, history='')
        size, _ = run_state.measure(data, run_state.HARD_BYTES)
        data['history'] = 'x' * (1048576 - size)
        orchestrator.save_run_state(data)
        before = self.path.read_bytes()
        with patch('shared.direct_media.DirectMediaAdapter.submit', side_effect=AssertionError), \
             patch('shared.db.tx', side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, '归档空间'):
                direct_takes.reserve(orchestrator.load_run_state('film'), {}, ('a',))
        self.assertEqual(before, self.path.read_bytes())
