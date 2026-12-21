"""Sandbox preparation deadlines recover without duplicate model execution."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edit-worker"))
sys.path.insert(0, str(ROOT / "experiments" / "video-agent"))
sys.path.insert(0, str(ROOT / "dsh-worker"))

import aliyun
from shared import db
from shared.errors import Failure, OperationError
from shared.lease import heartbeat
from tools import Tools


class Cursor:
    def __init__(self, execution_id=None):
        self.execution_id = execution_id
        self.queries = []
        self.last_sql = ""

    def execute(self, sql, args=None):
        self.last_sql = sql
        self.queries.append((sql, args))
        if sql.startswith("SELECT execution_id"):
            return 1
        if sql.startswith("UPDATE media_jobs SET phase='queued'"):
            return 1
        return 1

    def fetchone(self):
        if self.last_sql.startswith("SELECT next_at"):
            return {"next_at": "future"}
        return {"execution_id": self.execution_id}


class SandboxRecovery(unittest.TestCase):
    def job(self):
        return {
            "id": "j" * 32, "conversation_id": "c" * 32, "turn_id": "t" * 32,
            "kind": "agent_edit", "phase": "allocating", "sandbox_id": "sandbox-old",
            "allocation_deadline": int(time.time()) - 1, "execution_deadline": None,
            "sandbox_retries": 0, "cancel_requested": None, "lease": "l" * 32,
        }

    def test_expired_preparation_retires_then_requeues_atomically(self):
        job = self.job()
        cursor = Cursor()

        @contextmanager
        def transaction():
            yield cursor

        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", side_effect=[dict(job), dict(job)]), \
             patch.object(aliyun, "retire", return_value=True) as retire, \
             patch.object(aliyun, "configured", side_effect=lambda key: {
                 "SANDBOX_PREPARATION_RETRIES": 1, "MEDIA_RETRY_SECONDS": 6,
             }[key]), \
             patch.object(aliyun.db, "event") as event, \
             patch.object(aliyun.db, "wake_media_after_commit") as wake, \
             patch.object(aliyun.media_queue, "pause", return_value=True) as queue_pause, \
             patch("shared.sandbox_authority.revoke") as revoke:
            self.assertTrue(aliyun.recover_expired_preparation(job))
        retire.assert_called_once()
        revoke.assert_called_once()
        event.assert_called_once()
        wake.assert_called_once_with(cursor, job["id"])
        queue_pause.assert_called_once()
        update = next(sql for sql, _ in cursor.queries if sql.startswith("UPDATE media_jobs SET phase='queued'"))
        self.assertIn("sandbox_id=NULL", update)
        self.assertIn("sandbox_retries=sandbox_retries+1", update)

    def test_started_execution_is_never_retried(self):
        job = self.job()
        cursor = Cursor(execution_id="e" * 32)

        @contextmanager
        def transaction():
            yield cursor

        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", return_value=dict(job)), \
             patch.object(aliyun, "configured", return_value=1), \
             patch.object(aliyun, "retire") as retire:
            self.assertFalse(aliyun.recover_expired_preparation(job))
        retire.assert_not_called()

    def test_retryable_capability_failure_reuses_the_same_job(self):
        job = {**self.job(), "allocation_deadline": int(time.time()) + 60}
        cursor = Cursor()
        failure = Failure("sandbox_capabilities_failed", "依赖检查失败", "sandbox_capabilities", retryable=True)

        @contextmanager
        def transaction():
            yield cursor

        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", side_effect=[dict(job), dict(job)]), \
             patch.object(aliyun, "retire", return_value=True) as retire, \
             patch.object(aliyun, "configured", side_effect=lambda key: {
                 "SANDBOX_PREPARATION_RETRIES": 1, "MEDIA_RETRY_SECONDS": 6,
             }[key]), \
             patch.object(aliyun.db, "event") as event, \
             patch.object(aliyun.db, "wake_media_after_commit") as wake, \
             patch.object(aliyun.media_queue, "pause", return_value=True) as queue_pause, \
             patch("shared.sandbox_authority.revoke"):
            self.assertTrue(aliyun.recover_failed_preparation(job, failure))
        retire.assert_called_once()
        queue_pause.assert_called_once()
        wake.assert_called_once_with(cursor, job["id"])
        payload = event.call_args.args[3]
        self.assertEqual(payload["stage"], "sandbox_retrying")
        self.assertIn("重新准备", payload["message"])

    def test_failed_media_turn_cannot_create_an_unbounded_new_job(self):
        cases=(('agent_edit','run_sandbox_task',{"instruction": "重新剪辑", "title": "重试", "input_mode": "none", "result_mode": "text", "expected_artifacts": []}),)
        for kind,tool,request in cases:
            with self.subTest(kind=kind):
                runtime = Tools({"id": "c" * 32, "lease": "l" * 32}, {"id": "t" * 32}, ROOT)
                runtime.request = {"kind": kind, "status": "failed", "job_id": "j" * 32}
                with self.assertRaises(OperationError) as caught:runtime.call(tool, request)
                self.assertEqual(caught.exception.failure.code, "sandbox_retry_requires_user")

    def test_public_correction_suppression_uses_retry_state_not_message_text(self):
        runtime=Tools({"id":"c"*32,"lease":"l"*32},{"id":"t"*32},ROOT)
        failure=OperationError(Failure('invalid_input','任意业务参数无效','input_validation','修正参数',True))
        runtime._call=Mock(side_effect=failure)
        with patch('tools.configured',return_value=5),self.assertRaises(OperationError):runtime.call('plan_init',{'topic':'first'})
        self.assertTrue(runtime.suppress_assistant)
        runtime._call=Mock(return_value={'ok':True})
        self.assertEqual(runtime.call('plan_init',{'topic':'second'}),{'ok':True})
        self.assertFalse(runtime.suppress_assistant)

    def test_workspace_conflict_does_not_spend_corrections_or_replay(self):
        from shared.errors import WorkspaceChanged, from_exception
        runtime = Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},ROOT)
        runtime._call = Mock(side_effect=WorkspaceChanged('工作区已更新'))
        with self.assertRaises(WorkspaceChanged) as caught:
            runtime.call('plan_patch', {'stage':'post_audio'})
        first = from_exception(caught.exception)
        self.assertEqual((first.code,first.phase,first.side_effect_state),('workspace_changed','publication','none'))
        self.assertFalse(runtime.tool_correction_failures)
        self.assertFalse(runtime.suppress_assistant)
        with self.assertRaises(OperationError) as duplicate:
            runtime.call('plan_patch', {'stage':'post_audio'})
        second = duplicate.exception.failure
        self.assertEqual((second.code,second.phase),(first.code,first.phase))
        self.assertFalse(second.retryable)
        runtime._call.assert_called_once()
        self.assertEqual(from_exception(ValueError('工作区已更新')).phase,'input_validation')

    def test_same_request_does_not_retain_arbitrary_failure_fields(self):
        runtime = Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},ROOT)
        runtime._call = Mock(side_effect=OperationError(Failure('x'*65536,'private','untrusted phase')))
        with self.assertRaises(OperationError):
            runtime.call('plan_patch', {})
        with self.assertRaises(OperationError) as duplicate:
            runtime.call('plan_patch', {})
        self.assertEqual(duplicate.exception.failure.phase,'execution')
        self.assertEqual(list(runtime.failed_tool_calls['plan_patch'].values()),[('execution_failed','execution')])
        runtime._call.assert_called_once()

    def test_schema_value_errors_share_bounded_correction_policy(self):
        runtime = Tools({'id': 'c' * 32, 'lease': 'l' * 32}, {'id': 't' * 32}, ROOT)
        args = {'instruction': '核对环境并报告', 'title': 'check', 'result_mode': 'text', 'expected_artifacts': []}
        with patch('tools.configured', return_value=1):
            with self.assertRaisesRegex(ValueError, 'input_mode'): runtime.call('run_sandbox_task', args)
            with self.assertRaises(OperationError) as same: runtime.call('run_sandbox_task', args)
            self.assertEqual(same.exception.failure.code, 'tool_same_input_rejected')
            self.assertIn('input_mode',same.exception.failure.message)
            with self.assertRaises(ValueError): runtime.call('run_sandbox_task', {**args, 'title': 'changed'})
            with self.assertRaises(OperationError) as exhausted:
                runtime.call('run_sandbox_task', {**args, 'input_mode': 'none'})
            self.assertEqual(exhausted.exception.failure.code, 'tool_correction_exhausted')

    def test_preparation_retry_limit_is_hard(self):
        job = {**self.job(), "allocation_deadline": int(time.time()) + 60, "sandbox_retries": 1}
        failure = Failure("sandbox_capabilities_failed", "依赖检查失败", "sandbox_capabilities", retryable=True)
        @contextmanager
        def transaction():
            yield Cursor()
        with patch.object(aliyun.db, "tx", transaction), \
             patch.object(aliyun.media, "owned", return_value=job), \
             patch.object(aliyun, "configured", return_value=1), \
             patch.object(aliyun, "retire") as retire:
            self.assertFalse(aliyun.recover_failed_preparation(job, failure))
        retire.assert_not_called()

    def test_media_heartbeat_expires_lease_at_wall_clock_deadline(self):
        cursor = Mock()
        cursor.execute.side_effect = [1,0,1,1]
        cursor.fetchone.return_value={'until_at':'future'}

        @contextmanager
        def transaction():
            yield cursor

        with patch("shared.lease.tx", transaction), patch("shared.lease.lease_settings", return_value=(45, .01)):
            with heartbeat("media_jobs", "j" * 32, "l" * 32) as check:
                time.sleep(.04)
                with self.assertRaises(db.LeaseLost):
                    check()
        queries = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("allocation_deadline<=UNIX_TIMESTAMP()" in sql for sql in queries))
        self.assertTrue(any("SET lease_until=NOW(6)" in sql for sql in queries))
        self.assertTrue(any("UPDATE media_job_queue SET lease_until=NOW(6)" in sql for sql in queries))


if __name__ == "__main__":
    unittest.main()
