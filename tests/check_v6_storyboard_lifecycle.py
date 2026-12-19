"""Real isolated MySQL evidence for storyboard fencing, budgets and original receipts."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest
from unittest.mock import patch

import check_director_model_lifecycle as fixtures
from shared import db, storyboards
from shared.errors import Cancelled, OperationError
from v6_lifecycle_hooks import lifecycle_evidence
from v6_generation_hooks import observed_logs


REF = {'sha256': '1' * 64, 'size': 20}


class StoryboardLifecycle(unittest.TestCase):
    setUp = fixtures.DirectorModelLifecycle.setUp
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    def prepare(self, scope, args):
        cid, lease, turn = scope
        return storyboards.prepare(cid, turn, lease, args)

    def reserve(self, scope, args, prepared=None):
        cid, lease, turn = scope
        return storyboards.reserve(cid, turn, lease, args, prepared or self.prepare(scope, args), REF, 20000)

    def task(self, scope, ident):
        with db.tx() as cur:
            return storyboards.read(cur, scope[0], ident)

    def complete(self, op, status='completed'):
        storyboards.started(op, db.ident())
        storyboards.publish(op, {'status': status, 'artifact_version': 1}, REF)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_frozen_model_survives_default_change_but_removal_blocks_new_calls(self):
        scope = self.scope()
        args = {'action': 'create', 'brief': '冻结原模型'}
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_MODEL': 'hy4-flash',
                                    'XIAOBAI_STORYBOARD_ALLOWED_MODELS': 'hy4-flash,new-model'}):
            operation = self.reserve(scope, args)
            self.complete(operation)
        revise = {'action': 'revise', 'task_id': operation['task_id'], 'expected_revision': 1, 'feedback': '改结尾'}
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_MODEL': 'new-model',
                                    'XIAOBAI_STORYBOARD_ALLOWED_MODELS': 'hy4-flash,new-model'}):
            prepared = self.prepare(scope, revise)
            self.assertEqual(prepared['effective_settings']['model'], 'hy4-flash')
            with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_ALLOWED_MODELS': 'new-model'}):
                with self.assertRaises(OperationError) as removed:
                    self.reserve(scope, revise, prepared)
                self.assertEqual(removed.exception.failure.code, 'storyboard_model_removed')
                self.assertEqual(self.prepare(scope, {'action': 'get', 'task_id': operation['task_id']})['task']['status'], 'completed')
                self.assertEqual(self.task(scope, operation['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_duplicate_create_is_accepted_once_under_two_connections(self):
        scope = self.scope()
        args = {'action': 'create', 'brief': '固定角色的空间连拍'}
        prepared = self.prepare(scope, args)
        barrier = Barrier(2)
        def reserve():
            barrier.wait(timeout=5)
            return self.reserve(scope, args, prepared)
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(sum('prior' not in row for row in rows), 1)
        with db.tx() as cur:
            cur.execute('SELECT request_count,revision FROM storyboard_tasks WHERE conversation_id=%s', (scope[0],))
            self.assertEqual(cur.fetchall(), [{'request_count': 1, 'revision': 1}])

    @lifecycle_evidence(tasks=1, operations=1)
    def test_completed_repeat_reuses_original_receipt(self):
        scope = self.scope()
        args = {'action': 'create', 'brief': '完成后重复点击'}
        op = self.reserve(scope, args)
        self.complete(op)
        prior = self.prepare(scope, args)['prior']
        self.assertEqual(prior['task_id'], op['task_id'])
        self.assertEqual(prior['state'], 'completed')
        self.assertEqual(db.decode(prior['result_ref']), REF)
        self.assertEqual(self.task(scope, op['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=1, operations=2)
    def test_reply_revision_cas_allows_only_one_concurrent_answer(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '需要角色分配'})
        self.complete(op, 'input-required')
        answers = [{'action': 'reply', 'task_id': op['task_id'], 'expected_revision': 1,
                    'message': message} for message in ('甲为老师', '乙为老师')]
        prepared = [self.prepare(scope, args) for args in answers]
        barrier = Barrier(2)
        def reserve(index):
            barrier.wait(timeout=5)
            try:
                return self.reserve(scope, answers[index], prepared[index])
            except OperationError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(reserve, range(2)))
        self.assertEqual(sum(row is not None for row in rows), 1)
        self.assertEqual(self.task(scope, op['task_id'])['revision'], 2)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_unknown_result_blocks_revision_without_releasing_history(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '断线场景'})
        storyboards.started(op, db.ident())
        storyboards.fail(op, 'socket_timeout', unknown=True)
        with self.assertRaises(OperationError) as error:
            self.prepare(scope, {'action': 'revise', 'task_id': op['task_id'], 'expected_revision': 1, 'feedback': '重试'})
        self.assertEqual(error.exception.failure.side_effect_state, 'unknown')
        self.assertEqual(self.task(scope, op['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=0, operations=0)
    def test_cancelled_parent_does_not_create_a_child(self):
        scope = self.scope()
        with db.tx() as cur:
            cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (scope[2],))
        with self.assertRaises(Cancelled):
            self.reserve(scope, {'action': 'create', 'brief': '取消后禁止创建'})
        with db.tx() as cur:
            cur.execute('SELECT id FROM storyboard_tasks WHERE conversation_id=%s LIMIT 1', (scope[0],))
            self.assertIsNone(cur.fetchone())

    @lifecycle_evidence(tasks=0, operations=0)
    def test_lease_expired_between_object_write_and_reserve_is_rejected(self):
        scope = self.scope()
        args = {'action': 'create', 'brief': '慢对象写入'}
        prepared = self.prepare(scope, args)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (scope[0],))
        with self.assertRaises(db.LeaseLost):
            self.reserve(scope, args, prepared)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_late_result_only_records_original_operation(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '旧租约的迟到结果'})
        storyboards.started(op, db.ident())
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease=%s WHERE id=%s', (db.ident(), scope[0]))
        with self.assertRaises(db.LeaseLost):
            storyboards.publish(op, {'status': 'completed', 'artifact_version': 1}, REF)
        storyboards.receipt(op, result_ref=REF)
        task = self.task(scope, op['task_id'])
        self.assertEqual(task['status'], 'working')
        self.assertIsNone(task['session_ref'])
        with db.tx() as cur:
            cur.execute('SELECT state,result_ref FROM storyboard_operations WHERE task_id=%s AND revision=1', (op['task_id'],))
            row = cur.fetchone()
            self.assertEqual(row['state'], 'completed')
            self.assertEqual(db.decode(row['result_ref']), REF)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_terminal_receipt_cannot_be_overwritten_by_late_failure(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '不能覆盖已完成结果'})
        self.complete(op)
        storyboards.fail(op, 'late_timeout', unknown=True)
        self.assertEqual(self.task(scope, op['task_id'])['status'], 'completed')
        prior = self.prepare(scope, {'action': 'create', 'brief': '不能覆盖已完成结果'})['prior']
        self.assertEqual(prior['state'], 'completed')

    @lifecycle_evidence(tasks=1, operations=1)
    def test_request_budget_failure_rolls_back_revision_and_operation(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '限额测试'})
        self.complete(op)
        args = {'action': 'revise', 'task_id': op['task_id'], 'expected_revision': 1, 'feedback': '增加动作'}
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_REQUEST_LIMIT': '1'}):
            with self.assertRaises(OperationError) as error:
                self.reserve(scope, args)
        self.assertIn('已用 1', error.exception.failure.message)
        self.assertIn('上限 1', error.exception.failure.message)
        self.assertEqual(self.task(scope, op['task_id'])['revision'], 1)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_cross_conversation_get_does_not_expose_reference(self):
        first, second = self.scope(), self.scope()
        op = self.reserve(first, {'action': 'create', 'brief': '用户甲'})
        self.complete(op)
        with self.assertRaises(OperationError) as error:
            self.prepare(second, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(error.exception.failure.code, 'storyboard_not_found')

    def change_lease(self, scope):
        lease = db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease=%s WHERE id=%s', (lease, scope[0]))
        return scope[0], lease, scope[2]

    @lifecycle_evidence(tasks=1, operations=1)
    def test_takeover_keeps_known_model_completion_when_local_result_was_not_saved(self):
        from shared import director_model_requests as ledger
        scope = self.scope()
        args = {'action': 'create', 'brief': '模型完成后进程退出'}
        prepared = self.prepare(scope, args)
        op = self.reserve(scope, args, prepared)
        request = ledger.reserve(prepared['session_id'], scope[1], scope[2], db.fingerprint(args))
        storyboards.started(op, request['request_id'])
        ledger.finish(request['request_id'], 'completed')
        resumed = self.change_lease(scope)
        with observed_logs(self, 'xiaobai.events', level='ERROR'):
            restored = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(restored['task']['status'], 'failed')
        original = restored['original_operation']
        self.assertEqual(original['side_effect_state'], 'completed')
        self.assertEqual(original['error_code'], 'storyboard_original_response_missing')
        self.assertIn('已完成', storyboards.original_failure(original).failure.message)
        self.assertEqual(self.task(resumed, op['task_id'])['request_count'], 1)
        # The previous worker may still deliver the same original response.
        # Recording it must not publish or schedule anything under the old lease.
        self.assertTrue(storyboards.receipt(op, result_ref=REF))
        self.assertEqual(self.task(resumed, op['task_id'])['status'], 'failed')
        task = self.task(resumed, op['task_id'])
        storyboards.recover_result(resumed[0], resumed[2], resumed[1], task,
            {'task_id': op['task_id'], 'revision': 1, 'status': 'completed', 'artifact_version': 1}, REF)
        self.assertEqual(self.task(resumed, op['task_id'])['status'], 'completed')
        self.assertEqual(self.task(resumed, op['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_get_adopts_late_original_failure_without_reopening_work(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '停止后保留原失败'})
        storyboards.started(op, db.ident())
        resumed = self.change_lease(scope)
        detail = storyboards.failure_record('cancelled', '用户停止后原模型结果未确认', side_effect='unknown')
        storyboards.fail(op, 'cancelled', unknown=True, failure=detail)
        self.assertEqual(self.task(resumed, op['task_id'])['status'], 'working')
        restored = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(restored['task']['status'], 'unknown')
        self.assertEqual(storyboards.original_failure(restored['original_operation']).failure.code, 'cancelled')
        with self.assertRaises(OperationError):
            self.prepare(resumed, {'action': 'reply', 'task_id': op['task_id'], 'expected_revision': 1,
                                  'message': '自动继续'})
        self.assertEqual(self.task(resumed, op['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_raw_response_checkpoint_is_immutable_and_does_not_publish_after_takeover(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '原响应检查点'})
        request_id = db.ident()
        storyboards.started(op, request_id)
        resumed = self.change_lease(scope)
        storyboards.response_receipt(op, request_id, REF)
        storyboards.response_receipt(op, request_id, REF)
        with self.assertRaises(OperationError) as conflict:
            storyboards.response_receipt(op, request_id, {**REF, 'size': 21})
        self.assertEqual(conflict.exception.failure.code, 'storyboard_response_conflict')
        with self.assertRaises(OperationError):
            storyboards.response_receipt(op, db.ident(), REF)
        self.assertEqual(self.task(resumed, op['task_id'])['status'], 'working')
        found = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        original = found['original_operation']
        self.assertEqual(original['side_effect_state'], 'completed')
        self.assertEqual(original['error_code'], 'storyboard_original_result_pending')
        self.assertEqual(db.decode(original['response_ref']), REF)
        self.assertEqual(self.task(resumed, op['task_id'])['request_count'], 1)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_process_exit_before_send_has_explicit_failure_and_old_worker_cannot_start(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '预留后进程退出'})
        resumed = self.change_lease(scope)
        found = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(found['task']['status'], 'failed')
        self.assertEqual(found['original_operation']['error_code'], 'storyboard_interrupted_before_send')
        with self.assertRaises(db.LeaseLost):
            storyboards.started(op, db.ident())

    @lifecycle_evidence(tasks=1, operations=1)
    def test_process_exit_after_send_is_unknown_and_late_receipt_can_be_explicitly_recovered(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '发送后进程退出'})
        storyboards.started(op, db.ident())
        resumed = self.change_lease(scope)
        found = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(found['task']['status'], 'unknown')
        self.assertEqual(found['original_operation']['state'], 'unknown')
        storyboards.receipt(op, result_ref=REF)
        self.assertEqual(self.task(scope, op['task_id'])['status'], 'unknown')
        session = {'task_id': op['task_id'], 'revision': op['revision'], 'status': 'completed', 'artifact_version': 1}
        storyboards.recover_result(resumed[0], resumed[2], resumed[1], found['task'], session, REF)
        task = self.task(scope, op['task_id'])
        self.assertEqual(task['status'], 'completed')
        self.assertEqual(task['request_count'], 1)
        self.assertEqual(db.decode(task['session_ref']), REF)

    @lifecycle_evidence(tasks=1, operations=1)
    def test_recovery_rejects_wrong_revision_object_or_cancelled_current_parent(self):
        scope = self.scope()
        op = self.reserve(scope, {'action': 'create', 'brief': '迟到方案校验'})
        storyboards.started(op, db.ident())
        storyboards.receipt(op, result_ref=REF)
        task = self.task(scope, op['task_id'])
        session = {'task_id': op['task_id'], 'revision': op['revision'], 'status': 'completed'}
        for changed, ref in (({**session, 'revision': 999}, REF), (session, {**REF, 'size': 99})):
            with self.subTest(changed=changed, ref=ref), self.assertRaises(OperationError):
                storyboards.recover_result(scope[0], scope[2], scope[1], task, changed, ref)
        with db.tx() as cur:
            cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (scope[2],))
        with self.assertRaises(Cancelled):
            storyboards.recover_result(scope[0], scope[2], scope[1], task, session, REF)
        self.assertEqual(self.task(scope, op['task_id'])['status'], 'working')


if __name__ == '__main__':
    unittest.main()
