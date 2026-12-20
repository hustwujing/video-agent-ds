"""Offline guard checks for the opted-in SQL suites."""
import os
import threading
import unittest
from unittest.mock import patch

from sql_case_capture import Profile, sql_evidence


class SQLCaptureGuard(unittest.TestCase):
    def test_other_classes_cannot_claim_sql_scope(self):
        with self.assertRaises(ValueError):
            sql_evidence(type('SQLBounded', (unittest.TestCase,), {}))

    def test_scope_needs_actual_isolated_method_statement_and_assertion(self):
        def method(self):
            self.assertTrue(True)
        self.name = "xiaobai_claim_check_expand_temporary"
        method = method.__get__(self)
        proof = Profile(method)
        import sys
        previous = sys.getprofile()
        with patch.dict(os.environ, XIAOBAI_DB_NAME='xiaobai_claim_check_expand_temporary'):
            try:
                sys.setprofile(proof)
                method()
            finally:
                sys.setprofile(previous)
        self.assertEqual(proof.methods, 1)
        self.assertEqual(proof.assertions, 1)
        self.assertFalse(proof.complete())
        connection = type("Connection", (), {"db": self.name.encode()})()
        proof.statement(connection, 'SELECT 1')
        self.assertTrue(proof.complete())
        proof.external = 1
        self.assertFalse(proof.complete())
        proof.external = 0
        proof.foreign = True
        self.assertFalse(proof.complete())
        proof.foreign = False
        proof.database = None
        self.assertFalse(proof.complete())

    def test_unknown_schema_or_admin_sql_fails_closed(self):
        self.restore_database = 'xiaobai_claim_check_inboxrestore_abcdef12'
        self.admin = object()
        proof = Profile(self.test_unknown_schema_or_admin_sql_fails_closed)
        proof.statement(self.admin, 'DROP DATABASE `' + self.restore_database + '`')
        self.assertTrue(proof.foreign)
        proof = Profile(self.test_unknown_schema_or_admin_sql_fails_closed)
        other = type("Connection", (), {"db": self.restore_database})()
        proof.statement(other, 'SELECT 1')
        self.assertTrue(proof.foreign)

    def test_tool_boundary_in_work_thread_is_observed(self):
        def call_tool():
            return 1
        proof = Profile(self.test_tool_boundary_in_work_thread_is_observed)
        previous = threading.getprofile()
        try:
            threading.setprofile(proof)
            child = threading.Thread(target=lambda: call_tool())
            child.start()
            child.join(3)
            self.assertFalse(child.is_alive())
        finally:
            threading.setprofile(previous)
        self.assertEqual(proof.tools, 1)
        self.assertFalse(proof.complete())

    def test_unrelated_or_extra_failure_never_proves_recovery(self):
        import json
        import logging
        from sql_case_capture import FaultLog
        selector = 'test_refresh_failure_and_cancel_are_terminal_without_replay'
        self.failed_job = 'owned-job'
        fields = dict(case=selector, execution_id='original', event='job.result.prepared',
                      kind='image_search', status='failed', job_id=self.failed_job, result_count=0,
                      error_code='media_job_failed', error_phase='media', reason='media_job_failed',
                      injection_point=selector)

        def observe(n=1, **overrides):
            capture = FaultLog(selector, 'original')
            try:
                for _ in range(n):
                    raw = json.dumps({**fields, **overrides})
                    capture.emit(logging.LogRecord('test', logging.INFO, '', 1, raw, (), None))
                return capture.errors(self, 'recovery')
            finally:
                capture.close()

        self.assertEqual(len(observe()), 1)
        for changes in ({'job_id': 'another'}, {'execution_id': 'another'}, {'n': 0}, {'n': 2},
                        {'result_count': 1}, {'error_phase': 'other'}, {'injection_point': 'other'}):
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                observe(**changes)

        selector = 'test_callback_insert_failure_rolls_back_result_events_and_quota'
        fields.update(case=selector, injection_point=selector, kind='edit_script',
                      error_code='edit_python_error', reason='edit_python_error', error_phase='execution')
        self.assertEqual(len(observe(n=2)), 2)
        for changes in ({'n':1}, {'n':3}, {'n':2,'kind':'image_search'}, {'n':2,'job_id':'other'}):
            with self.subTest(changes=changes), self.assertRaises(AssertionError):
                observe(**changes)
