"""Opt-in evidence for reviewed SQL-only suites, using the real unittest outcome.

No inference from a green test alone. Profile the selected method, its assertions,
driver statements and tool entry points, including new worker threads. The
external runner independently scans the complete process output.
"""
import hashlib
import logging
import json
import os
from pathlib import Path
import sys
import threading
import unittest
import uuid

from scripts.real_machine_acceptance import ProcessCollector
from shared import telemetry
from v6_research_hooks import OwnedRedis


SQL_CLASSES = {
    'check_sandbox_diagnostics': 'SandboxDiagnostics',
    'check_fixture_cleanup': 'FixtureCleanup',
    'check_edit_failure_diagnostics': 'EditFailureHandoff',
    'check_sql_bounded': 'SQLBounded',
    'check_sql_scheduling': 'SchedulingSQL',
    'check_sql_sse': 'SQLSSE',
    'check_sql_scan_budget': 'SQLScanBudget',
    'check_sql_remediation': 'Remediation',
    'check_sql_roundtrips': 'SQLRoundTrips',
    'check_v4_interactions': 'Interactions',
    'check_v4_script_confirmation': 'ScriptConfirmation',
    'check_director_inbox': 'InboxSQL',
}


SQL_FAULTS = {
    'test_queued_batch_all_or_nothing_and_cannot_start':
        ('check_credit_expiry', 'credit_hold_expired', 'admission', 1, {'result_count': 0}),
    'test_queued_concurrent_cancellation':
        ('check_credit_expiry', 'credit_hold_expired', 'admission', 1, {'result_count': 0}),
    'test_large_queued_batch_one_transaction':
        ('check_credit_expiry', 'credit_hold_expired', 'admission', 1, {'result_count': 0}),
    'test_restart_retains_committed_counter_and_rejects_missing_projection':
        ('test_material_cache_counter', 'projection_missing', 'cache_update', 1, {'result_count': 0}),
    'test_failed_result_and_private_callback_commit_once_across_workers':
        ('check_edit_failure_diagnostics','edit_python_error','execution',1,{'result_count':0}),
    'test_callback_insert_failure_rolls_back_result_events_and_quota':
        ('check_edit_failure_diagnostics','edit_python_error','execution',2,{'result_count':0}),
    'test_append_keeps_admission_quota_and_does_not_claim_another_executor':
        ('check_director_inbox', 'account_limit', 'admission', 1, {'limit': 2}),
    'test_each_external_source_oldest_rejects_without_internal_or_history_scan':
        ('check_sql_roundtrips', 'queue_count_or_age', 'admission', 5, {'total': 1, 'limit': 90}),
    'test_generation_admission_scalar_preserves_global_provider_cap':
        ('check_sql_scheduling', 'generation_inflight', 'admission', 2, {'limit': 4}),
    'test_media_expiry_is_not_hidden_by_admission_eligibility':
        ('check_sql_scheduling', 'queue_wait_timeout', 'admission', 1, {'result_count': 0}),
    'test_refresh_failure_and_cancel_are_terminal_without_replay':
        ('check_v4_interactions', 'media_job_failed', 'media', 1, {'result_count': 0}),
}


class FaultLog(logging.Handler):
    """Only match the declared fault at its original operation, never by status alone."""
    def __init__(self, selector, execution):
        super().__init__()
        self.selector, self.execution = selector, execution
        self.records = []
        self.collector = ProcessCollector()
        self.collector.add_source('process_output')

    def emit(self, record):
        raw = record.getMessage()
        self.collector.feed('process_output', (raw + '\n').encode())
        if len(self.records) < 16:
            item = json.loads(raw)
            if item.get('injection_point') == self.selector and item.get('event') in (
                    'admission.rejected', 'job.result.prepared'):
                self.records.append(item)

    def errors(self, owner, recovery):
        self.collector.finish_source('process_output')
        actual = [item for item in self.collector.observations if item['signals']]
        if self.selector not in SQL_FAULTS:
            return []  # The outer review independently rejects undeclared signals.
        _, code, phase, count, data = SQL_FAULTS[self.selector]
        if self.collector.missing or len(actual) != count or len(self.records) != count:
            raise AssertionError('Incorrect number of injected SQL failures')
        errors = []
        for index, (item, raw) in enumerate(zip(actual, self.records)):
            if (raw.get('execution_id') != self.execution or raw.get('case') != self.selector
                    or item.get('error_code') != code or item.get('error_phase') != phase
                    or item.get('reason') != code or item.get('injection_point') != self.selector
                    or any(item['data'].get(k) != v for k, v in data.items())):
                raise AssertionError('SQL failure identity or measurements differ')
            if code in ('media_job_failed', 'queue_wait_timeout', 'edit_python_error', 'credit_hold_expired'):
                kind = {'media_job_failed':'image_search','queue_wait_timeout':'video_read',
                        'edit_python_error':'edit_script','credit_hold_expired':'run_generation'}[code]
                if (raw.get('event') != 'job.result.prepared' or raw.get('kind') != kind
                        or raw.get('job_id') != owner.failed_job or raw.get('status') != 'failed'):
                    raise AssertionError('SQL failure has no matching original job')
                if code == 'credit_hold_expired' and (
                        raw.get('conversation_id') != owner.cid or raw.get('side_effect_state') != 'none'):
                    raise AssertionError('Expiry must match an unsubmitted job in this conversation')
            else:
                category = ('generation', 'image_generation')[index] if code == 'generation_inflight' else 'dialogue'
                key = {'account_limit': 'personal_tasks', 'queue_count_or_age': 'oldest_wait_seconds',
                       'generation_inflight': 'current'}[code]
                value = raw.get(key)
                if (raw.get('event') != 'admission.rejected' or raw.get('category') != category
                        or type(value) not in (int, float)
                        or (value < 86400 if code == 'queue_count_or_age' else value != data['limit'])):
                    raise AssertionError('Unexpected admission rejection')
            errors.append(dict(code=code, phase=phase, count=1, reason=item['reason'], data=item['data'],
                               injection_point=self.selector, recovery_asserted=True,
                               observation_refs=[item['sha256']], recovery_refs=[recovery]))
        return errors


def admission_fault(case):
    """Label only the call expected to reject. The actual reason is logged by admission."""
    selector = case._testMethodName
    _, code, phase, _, _ = SQL_FAULTS[selector]
    return telemetry.bind(injection_point=selector, error_code=code, error_phase=phase)


class Profile:
    def __init__(self, method):
        self.method = method.__code__
        self.methods = self.assertions = self.statements = self.tools = self.external = 0
        self.owner = getattr(method, "__self__", None)
        self.database = None
        self.active = self.foreign = False
        self.restore = None
        self.restore_statements = 0
        self.restore_closed = False

    def __call__(self, frame, event, arg):
        if event == 'return' and frame.f_code is self.method:
            self.active = False
        if event != 'call':
            return
        code = frame.f_code
        module = frame.f_globals.get('__name__', '')
        if code is self.method:
            self.methods += 1
            self.active = True
            name = getattr(self.owner, 'name', '')
            if name == os.getenv('XIAOBAI_DB_NAME') and name.startswith(
                    ('xiaobai_claim_check_expand_', 'xiaobai_claim_check_v4_discovery_',
                     'xiaobai_claim_check_provider_delete_')):
                self.database = name.encode()
        elif code.co_name == 'execute' and module == 'pymysql.cursors':
            if self.active:
                cursor = frame.f_locals.get('self')
                self.statement(getattr(cursor, 'connection', None), frame.f_locals.get('query'))
        elif self.active and module == 'unittest.case' and code.co_name.startswith('assert'):
            self.assertions += 1
        elif (module.split('.')[-1] in {'tools', 'mcp', 'agent', 'sandbox_agent'}
              or code.co_name in {'call_tool', 'run_cli', 'execute_tool', 'run_agent'}):
            self.tools += 1
        elif module == 'subprocess' and code.co_name == '_execute_child':
            self.external += 1

    def statement(self, connection, query):
        database = getattr(connection, 'db', None)
        if isinstance(database, str):
            database = database.encode()
        if self.database and database == self.database:
            self.statements += 1
            return
        # Inbox backup validation creates its own second schema. Bind its
        # lifetime to the exact admin connection and both DDL operations.
        target = getattr(self.owner, 'restore_database', '')
        if target.startswith('xiaobai_claim_check_inboxrestore_') and not self.restore_closed:
            if connection is not None and connection is getattr(self.owner, 'admin', None):
                if not self.restore and query == (
                        f'CREATE DATABASE `{target}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci'):
                    self.restore = target.encode()
                    return
                if self.restore == target.encode() and query == f'DROP DATABASE `{target}`':
                    self.restore_closed = True
                    return
            elif database and database == self.restore == target.encode():
                self.restore_statements += 1
                return
        self.foreign = True

    def complete(self):
        return (self.database is not None and not self.foreign and not self.active
                and (not self.restore or (self.restore_closed and 0 < self.restore_statements <= 100000))
                and self.methods == 1 and 0 < self.statements <= 100000
                and 0 < self.assertions <= 100000 and self.tools == self.external == 0)


def emit(record):
    raw = json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n'
    if len(raw) > 8192:
        raise ValueError('SQL evidence exceeded its record bound')
    sys.stdout.write('\n' + raw)
    sys.stdout.flush()
    return hashlib.sha256(raw.encode()).hexdigest()


def outcome(result):
    return tuple(len(getattr(result, field)) for field in
                 ('errors', 'failures', 'skipped', 'expectedFailures', 'unexpectedSuccesses'))


def sql_evidence(cls):
    if (not issubclass(cls, unittest.TestCase) or cls.run != unittest.TestCase.run
            or SQL_CLASSES.get(Path(sys.modules[cls.__module__].__file__).stem) != cls.__name__):
        raise ValueError('SQL evidence requires an explicitly reviewed test class')
    original = cls.run
    setup, setup_class = cls.setUp, cls.setUpClass

    class Cache(OwnedRedis):
        pass

    @classmethod
    def start(test_class):
        Cache.setUpClass()
        test_class.addClassCleanup(Cache.tearDownClass)
        setup_class()

    def prepare(self):
        # Separate unittest's partial progress line from the first real log record.
        sys.stderr.write('\n')
        sys.stderr.flush()
        setup(self)
        # The SQL SSE fixture installs its own per-test limiter namespace.
        # Its replacement instance must see that same namespace.
        if cls.__name__ == 'SQLSSE':
            return
        previous = {k: os.environ.get(k) for k in ('XIAOBAI_REDIS_URL', 'XIAOBAI_REDIS_PREFIX')}

        def restore():
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)
        os.environ.update(XIAOBAI_REDIS_URL=Cache.redis_url, XIAOBAI_REDIS_PREFIX='sql-review:' + uuid.uuid4().hex)

    def run(self, result=None):
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            return original(self, result)
        selector, execution = self._testMethodName, uuid.uuid4().hex
        profile = Profile(getattr(self, selector))
        previous, count = outcome(result), result.testsRun
        scope = dict(case=selector, execution_id=execution)
        with telemetry.bind(**scope):
            start = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            faults = FaultLog(selector, execution) if selector in SQL_FAULTS else None
            if faults:
                telemetry.configure()
                telemetry.log.addHandler(faults)
            threading.setprofile(profile)
            try:
                sys.setprofile(profile)
                returned = original(self, result)
                intact = sys.getprofile() is profile and threading.getprofile() is profile
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
                if faults:
                    telemetry.log.removeHandler(faults)
                    faults.close()
            if (not intact or not profile.complete() or threading.active_count() != 1
                    or outcome(result) != previous or result.testsRun != count + 1):
                return returned
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=profile.statements, matched_count=profile.assertions))
            sources = [{'source_id': 'process_output'}]
            routing = dict(complete=True, mode='not_applicable', sources=sources,
                           absence_asserted=True, agent_calls=profile.tools,
                           reason='Reviewed isolated SQL path; no Agent, tool handoff or subprocess observed')
            logs = dict(complete=True, sources=sources, phases=['execution'],
                        phase_refs={'execution': [start, end]}, errors=faults.errors(self, end) if faults else [])
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=execution), collection_scope='isolated_process',
                      process_logs=logs, tool_routing=routing)))
        return returned

    cls.setUpClass = start
    cls.setUp = prepare
    cls.run = run
    return cls
