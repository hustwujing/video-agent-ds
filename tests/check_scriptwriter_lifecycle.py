"""Owned MySQL fixtures: writer fencing, frozen settings and original receipts."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest
from unittest.mock import patch

import check_director_model_lifecycle as fixtures
from shared import db, scriptwriters as writer
from shared.errors import Cancelled, OperationError
from todos_writer_evidence import writer_case


REF = {'sha256': '1' * 64, 'size': 20}
SECOND = {'sha256': '2' * 64, 'size': 30}
CREATE = {'action': 'create', 'brief': {'production_mode': 'script', 'topic': '相遇'}}


class WriterLifecycle(unittest.TestCase):
    setUp = fixtures.DirectorModelLifecycle.setUp
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    def prepare(self, scope, args):
        return writer.prepare(scope[0], scope[2], scope[1], args)

    def reserve(self, scope, args=CREATE, prepared=None):
        return writer.reserve(scope[0], scope[2], scope[1], args,
            prepared or self.prepare(scope, args), REF, 20000 if args['action'] in writer.MODEL_ACTIONS else 0)

    def task(self, scope, ident):
        with db.tx() as cur:
            return writer.read(cur, scope[0], ident)

    def session(self, scope, op, status='completed'):
        task = self.task(scope, op['task_id'])
        return {'task_id': op['task_id'], 'revision': op['revision'], 'status': status,
                'artifact_version': task['artifact_version'] + int(status == 'completed'),
                'content_sha256': 'a' * 64,
                'settings_hash': task['effective_settings']['settings_hash']}

    def complete(self, scope, op, status='completed', ref=REF):
        if op['action'] in writer.MODEL_ACTIONS:
            writer.started(op, db.ident())
        writer.publish(op, self.session(scope, op, status), ref)

    def change_lease(self, scope):
        lease = db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease=%s WHERE id=%s', (lease, scope[0]))
        return scope[0], lease, scope[2]

    @writer_case(tasks=1, actions=['create'], started=1, published=1, recovered=0)
    def test_two_connections_accept_identical_create_once(self):
        scope = self.scope()
        prepared = self.prepare(scope, CREATE)
        barrier = Barrier(2)
        def call(_):
            barrier.wait(timeout=5)
            return self.reserve(scope, prepared=prepared)
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(call, range(2)))
        self.assertEqual(sum('prior' not in row for row in rows), 1)
        op = next(row for row in rows if 'prior' not in row)
        self.assertEqual(self.task(scope, op['task_id'])['request_count'], 1)
        self.complete(scope, op)
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_ENABLED': '0'}):
            self.assertEqual(self.prepare(scope, CREATE)['prior']['state'], 'completed')
            self.assertEqual(self.prepare(scope, {'action': 'get', 'task_id': op['task_id']})['task']['revision'], 1)
            with self.assertRaises(OperationError):
                self.reserve(scope, {**CREATE, 'brief': {'topic': '另一稿'}})

    @writer_case(tasks=1, actions=['create', 'reply'], started=2, published=2, recovered=0)
    def test_concurrent_answers_cas_and_clarification_has_no_artifact_version(self):
        scope = self.scope()
        op = self.reserve(scope)
        self.complete(scope, op, 'input-required')
        self.assertEqual(self.task(scope, op['task_id'])['artifact_version'], 0)
        choices = [{'action': 'reply', 'task_id': op['task_id'], 'expected_revision': 1,
                    'message': message} for message in ('甲主角', '乙主角')]
        prepared = [self.prepare(scope, args) for args in choices]
        barrier = Barrier(2)
        def call(index):
            barrier.wait(timeout=5)
            try:
                return self.reserve(scope, choices[index], prepared[index])
            except OperationError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(call, range(2)))
        self.assertEqual(sum(row is not None for row in rows), 1)
        op = next(row for row in rows if row)
        self.complete(scope, op, ref=SECOND)
        first = self.prepare(scope, {'action': 'get', 'task_id': op['task_id'], 'artifact_version': 1})
        self.assertEqual(first['original_operation']['revision'], 2)
        self.assertEqual(db.decode(first['original_operation']['result_ref']), SECOND)

    @writer_case(tasks=1, actions=['create'], started=0, published=0, recovered=0)
    def test_cancel_expiry_and_cross_conversation_never_reserve(self):
        scope = self.scope()
        prepared = self.prepare(scope, CREATE)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (scope[0],))
        with self.assertRaises(db.LeaseLost):
            self.reserve(scope, prepared=prepared)
        other = self.scope()
        with db.tx() as cur:
            cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (other[2],))
        with self.assertRaises(Cancelled):
            self.reserve(other)
        valid = self.scope()
        op = self.reserve(valid)
        with self.assertRaises(OperationError):
            self.prepare(self.scope(), {'action': 'get', 'task_id': op['task_id']})

    @writer_case(tasks=1, actions=['create', 'revise'], started=1, published=1, recovered=0)
    def test_frozen_settings_survive_configuration_change_and_new_prepare_race(self):
        scope = self.scope()
        prepared = self.prepare(scope, CREATE)
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_MODEL': 'other-model',
                                     'XIAOBAI_SCRIPT_WRITER_ALLOWED_MODELS': 'other-model,hy4-flash'}):
            with self.assertRaises(OperationError) as error:
                self.reserve(scope, prepared=prepared)
            self.assertEqual(error.exception.failure.code, 'scriptwriter_settings_changed')
        op = self.reserve(scope)
        self.complete(scope, op)
        frozen = self.task(scope, op['task_id'])['effective_settings']
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_MODEL': 'other-model',
                                     'XIAOBAI_SCRIPT_WRITER_ALLOWED_MODELS': 'other-model,hy4-flash'}):
            args = {'action': 'revise', 'task_id': op['task_id'], 'expected_revision': 1, 'feedback': '更简洁'}
            prepared = self.prepare(scope, args)
            self.assertEqual(prepared['effective_settings'], frozen)
            newer = self.reserve(scope, args, prepared)
        self.assertEqual(newer['revision'], 2)

    @writer_case(tasks=1, actions=['create', 'edit'], started=1, published=2, recovered=0)
    def test_local_edit_consumes_no_model_budget_and_invalid_publish_rolls_back(self):
        scope = self.scope()
        op = self.reserve(scope)
        self.complete(scope, op)
        before = self.task(scope, op['task_id'])
        with db.tx() as cur:
            cur.execute('UPDATE scriptwriter_tasks SET confirmed_artifact_version=1,confirmed_hash=%s,confirmation_gate_id=%s '
                        'WHERE task_id=%s', ('a' * 64, db.ident(), op['task_id']))
        args = {'action': 'edit', 'task_id': op['task_id'], 'expected_revision': 1,
                'dialogue_edits': [{'line_id': 'line-1', 'text': '再见'}]}
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_REQUEST_LIMIT': '1'}):
            edited = self.reserve(scope, args)
        invalid = {**self.session(scope, edited), 'settings_hash': '0' * 64}
        with self.assertRaises(OperationError):
            writer.publish(edited, invalid, SECOND)
        self.assertEqual(self.task(scope, op['task_id'])['artifact_version'], 1)
        self.complete(scope, edited, ref=SECOND)
        after = self.task(scope, op['task_id'])
        for key in ('request_count', 'reserved_tokens', 'reserved_seconds'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['artifact_version'], 2)
        self.assertEqual(after['confirmed_artifact_version'], 0)
        self.assertIsNone(after['confirmed_hash'])
        self.assertIsNone(after['confirmation_gate_id'])
        historical = self.prepare(scope, {'action': 'get', 'task_id': op['task_id'], 'artifact_version': 1})
        self.assertEqual(db.decode(historical['original_operation']['result_ref']), REF)

    @writer_case(tasks=1, actions=['create'], started=1, published=0, recovered=0)
    def test_unknown_blocks_new_revision_and_late_failure_cannot_weaken_fact(self):
        scope = self.scope()
        op = self.reserve(scope)
        writer.started(op, db.ident())
        writer.fail(op, 'timeout', unknown=True)
        writer.fail(op, 'late_local_failure')
        self.assertEqual(self.task(scope, op['task_id'])['status'], 'unknown')
        with self.assertRaises(OperationError):
            self.reserve(scope, {'action': 'revise', 'task_id': op['task_id'], 'expected_revision': 1, 'feedback': '重发'})

    @writer_case(tasks=2, actions=['create', 'create'], started=1, published=0, recovered=1)
    def test_late_result_requires_current_parent_and_exact_original_version(self):
        scope = self.scope()
        op = self.reserve(scope)
        request_id = db.ident()
        writer.started(op, request_id)
        session = self.session(scope, op)
        resumed = self.change_lease(scope)
        with self.assertRaises(db.LeaseLost):
            writer.publish(op, session, REF)
        writer.response_receipt(op, request_id, SECOND)
        writer.receipt(op, result_ref=REF, artifact_version=1)
        self.assertIsNone(self.task(resumed, op['task_id'])['session_ref'])
        task = self.task(resumed, op['task_id'])
        with self.assertRaises(OperationError):
            writer.recover_result(resumed[0], resumed[2], resumed[1], task, {**session, 'artifact_version': 2}, REF)
        with self.assertRaises(OperationError):
            writer.recover_result(resumed[0], resumed[2], resumed[1], task, session, SECOND)
        newer=self.reserve(resumed,{**CREATE,'brief':{'production_mode':'script','topic':'新任务'}})
        writer.recover_result(resumed[0], resumed[2], resumed[1], task, session, REF)
        with db.tx() as cur:
            cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(resumed[0],))
            self.assertEqual(cur.fetchone()['writer_task_id'],newer['task_id'])
        writer.fail(op, 'late_timeout', unknown=True)
        self.assertEqual(self.task(resumed, op['task_id'])['status'], 'completed')
        self.assertEqual(self.task(resumed, op['task_id'])['request_count'], 1)
        with self.assertRaises(OperationError):
            writer.receipt(op, result_ref=SECOND)

    @writer_case(tasks=1, actions=['create'], started=1, published=0, recovered=0)
    def test_takeover_keeps_checkpoint_and_global_model_completed_fact(self):
        from shared import director_model_requests as ledger
        scope = self.scope()
        prepared = self.prepare(scope, CREATE)
        op = self.reserve(scope, prepared=prepared)
        request = ledger.reserve(prepared['session_id'], scope[1], scope[2], db.fingerprint(CREATE))
        writer.started(op, request['request_id'])
        ledger.finish(request['request_id'], 'completed')
        resumed = self.change_lease(scope)
        got = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})
        self.assertEqual(got['task']['status'], 'failed')
        self.assertEqual(got['original_operation']['side_effect_state'], 'completed')
        self.assertEqual(got['original_operation']['error_code'], 'scriptwriter_original_response_missing')
        writer.response_receipt(op, request['request_id'], SECOND)
        with self.assertRaises(OperationError):
            writer.response_receipt(op, db.ident(), SECOND)
        with self.assertRaises(OperationError):
            writer.response_receipt(op, request['request_id'], REF)
        detail = writer.failure_record('parse_failed', '结果结构错误', side_effect='none')
        writer.receipt(op, error_code='parse_failed', failure=detail)
        got = self.prepare(resumed, {'action': 'get', 'task_id': op['task_id']})['original_operation']
        self.assertEqual(writer.original_failure(got).failure.side_effect_state, 'completed')

    @writer_case(tasks=1, actions=['create'], started=1, published=1, recovered=0)
    def test_budget_and_event_failure_rollback_task_and_operation(self):
        scope = self.scope()
        with patch('shared.scriptwriters.db.event', side_effect=RuntimeError('injected rollback')):
            with self.assertRaises(RuntimeError):
                self.reserve(scope)
        with db.tx() as cur:
            cur.execute('SELECT id FROM scriptwriter_tasks WHERE conversation_id=%s LIMIT 1', (scope[0],))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT id FROM director_context_state WHERE conversation_id=%s',(scope[0],))
            self.assertIsNone(cur.fetchone())
        op = self.reserve(scope)
        self.complete(scope, op)
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_REQUEST_LIMIT': '1'}):
            with self.assertRaises(OperationError):
                self.reserve(scope, {'action': 'revise', 'task_id': op['task_id'], 'expected_revision': 1, 'feedback': '续写'})
        self.assertEqual(self.task(scope, op['task_id'])['revision'], 1)


if __name__ == '__main__':
    unittest.main()
