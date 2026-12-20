"""Original failures must reach the right rendered job in the owned conversation."""
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

from discovery_notice import check_notice
from v4_workflow_capture import V4Capture


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(cid='1'*32)
        cookie = Mock(value='test')
        cookie.name = 'xiaobai_session'
        self.client.cookies = [cookie]
        self.client.remaining.return_value = 100
        self.message = 'B 站要求额外验证。不能据此判断没有匹配结果。请上传素材或提供参考链接。'
        self.job = dict(id='2'*32, kind='reference_discover', status='completed')
        self.result = dict(partial_result=True, warning_count=1, user_message=self.message,
                           warnings=[dict(reason='verification_required')])
        self.view = dict(writes=[], errors=[], verdicts=[dict(id=self.job['id'], visible=True,
                         message_sha256=hashlib.sha256(self.message.encode()).hexdigest())])

    def check(self):
        with patch('discovery_notice.db.tx') as tx, patch('discovery_notice.run') as run, \
                patch.dict('os.environ', NODE_PATH='test', CHROME_PATH='test'):
            tx.return_value.__enter__.return_value.fetchall.return_value = [
                dict(self.job, result=json.dumps(self.result))]
            run.return_value = Mock(returncode=0, stdout=json.dumps(self.view).encode())
            return check_notice(self.client)

    def test_verified(self):
        self.assertTrue(self.check()['observed'])

    def test_missing_reason_or_action(self):
        for missing in ('B 站要求额外验证','上传素材','不能据此判断'):
            self.result['user_message'] = self.message.replace(missing, '')
            with self.assertRaises(ValueError):
                self.check()

    def test_unrelated_hidden_changed_or_written(self):
        for key, value in (('visible',False),('id','3'*32),('message_sha256','0'*64)):
            with patch.dict(self.view['verdicts'][0], {key:value}), self.assertRaises(ValueError):
                self.check()
        self.view['writes'].append('POST')
        with self.assertRaises(ValueError):
            self.check()

    def test_video_candidates_need_a_visible_choice(self):
        self.result['video_candidates'] = [{'title':'example'}]
        with self.assertRaises(ValueError):
            self.check()

    def test_no_failure_cannot_prove_notice(self):
        self.result = dict(partial_result=False, warning_count=0)
        self.assertEqual(self.check(), dict(observed=False))
        self.result['warning_count'] = 1
        with self.assertRaises(ValueError):
            self.check()

    def test_original_callback_and_job_required(self):
        capture = object.__new__(V4Capture)
        capture.selector = 'live_v4_reference_notice'
        capture.record = Mock()
        report = dict(conversation_id=self.client.cid, denied_requests=[], steps=[dict(observed=True, **self.view)],
                      requests=[dict(result=dict(turn_id='a'))], turns=[dict(id='a'),dict(id='b')], jobs=[self.job])
        capture.record_workflow(report)
        capture.record.assert_called_once()
        self.job['id'] = '4'*32
        with self.assertRaises(ValueError):
            capture.record_workflow(report)
