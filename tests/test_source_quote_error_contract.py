"""Actual local compiler/quote rejection before SQL; not a live SQL case."""
import unittest
from unittest.mock import patch

from tests import test_continuation_quote as fixture
from shared import db
from shared.errors import OperationError


class SourceQuoteErrorContract(unittest.TestCase):
    setUp = fixture.ContinuationQuote.setUp
    save = fixture.ContinuationQuote.save

    def test_missing_reference_error_and_no_authorization_transaction(self):
        self.state = fixture.orchestrator.init_run_plan(
            blueprint_id='free_create', topic='原创教室',
            script_shots=[{'prompt': '窗前的老师抬头。', 'dialogue': '早上好。',
                           'requires_source_video': True}])
        self.rid = self.state['run_id']
        self.rdir = self.root / 'runs' / self.rid
        self.parent = self.state['video_shots'][0]['shot_id']
        self.save()
        before = (self.rdir / 'run_state.json').read_bytes()
        with patch.object(db, 'tx', side_effect=AssertionError('No authorization transaction')) as tx, \
             patch.object(db, 'connect', side_effect=AssertionError('No database connection')) as connection:
            view = self.context.cli(['run-get', '--run-id', self.rid], self.root)
            self.assertIn(self.parent, view['summary']['missing_reference_video_shot_ids'])
            with self.assertRaises(OperationError) as caught:
                self.context.approval(self.rid, {'phase': 'smoke', 'shot_ids': [self.parent], 'summary': '仅试拍'})
            failure = caught.exception.failure
            self.assertEqual(failure.code, 'generation_quote_failed')
            self.assertEqual(failure.phase, 'generation_quote')
            self.assertEqual(failure.side_effect_state, 'none')
            self.assertFalse(failure.retryable)
            self.assertEqual(failure.message, '无法报价：缺少必需参考素材（失败 1 项，阻塞 0 项）')
            self.assertEqual(failure.guidance, '核对原依赖与当前方案后重新报价；尚未提交生成')
            self.assertEqual(len(self.raw), 1)
            self.assertFalse(self.raw[0]['ok'])
            self.assertEqual(len(self.raw[0]['video_results']), 1)
            self.assertEqual(self.raw[0]['video_results'][0]['error']['code'], 'MISSING_LOCAL_ASSETS')
            tx.assert_not_called(); connection.assert_not_called()
            after = self.context.cli(['run-get', '--run-id', self.rid], self.root)
            self.assertEqual(after['summary']['missing_reference_video_shot_ids'],
                             view['summary']['missing_reference_video_shot_ids'])
        self.assertEqual((self.rdir / 'run_state.json').read_bytes(), before)


if __name__ == '__main__': unittest.main()
