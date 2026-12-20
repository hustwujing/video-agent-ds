"""Observe selected isolated API and scheduling cases, including fixture cleanup."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unittest
import uuid

from scripts.real_machine_acceptance import ProcessCollector
from shared import telemetry
from sql_case_capture import Profile, emit, outcome
from v6_research_hooks import OwnedRedis

REVIEWED = {
    'check_auth_reasons': 'AuthReasons',
    'check_distributed_handoffs': 'DistributedHandoffs',
    'check_task_activity_sql': 'ActivitySQL',
    'check_media_scheduler_sql': 'MediaSchedulerSQL',
    'check_task_sources': 'TaskSources',
    'check_submission_burst': 'SubmissionBurst'
}
REJECTIONS = {
    'test_missing_and_invalid_credentials_do_not_query_any_dependency': [401] * 6,
    'test_unknown_session_is_not_claimed_expired': [401],
    'test_expired_session_is_explicit_and_cannot_fill_cache': [401],
    'test_revoked_row_is_not_authorized_or_hidden_as_missing': [401],
    'test_cleanup_of_expired_row_reports_only_known_evidence': [401, 401],
    'test_logout_invalidates_original_session_without_new_identity': [401],
    'test_redis_failure_is_retryable_503_not_session_expiration': [503] * 3,
    'test_database_failure_is_not_a_login_redirect': [503],
    'test_first_action_pair_and_retry_keep_one_persisted_task': [503],
    'test_zero_extra_budget_reproduces_first_message_rejection': [503],
    'test_upload_batch_recovers_original_ticket_and_keeps_exact_bytes': [503, 503],
}
NO_SQL = {
    'test_missing_and_invalid_credentials_do_not_query_any_dependency',
    'test_redis_failure_is_retryable_503_not_session_expiration',
    'test_database_failure_is_not_a_login_redirect',
}


def review_api_logs(folder):
    reviews = []
    for name in ('a', 'b'):
        with (folder / (name + '.log')).open('rb') as stream:
            raw = stream.read(262145)
        if not raw or len(raw) > 262144:
            raise AssertionError('API child log missing or over byte limit')
        collector = ProcessCollector()
        collector.add_source(name)
        collector.feed(name, raw)
        collector.finish_source(name)
        events = collector.observations
        startup, shutdown = b'Application startup complete', b'Application shutdown complete'
        if (collector.missing or any(row['signals'] or row['event'].startswith(('tool.', 'mcp.')) for row in events)
                or raw.count(startup) != 1 or raw.count(shutdown) != 1 or raw.index(startup) > raw.index(shutdown)):
            raise AssertionError('Incomplete or unexpected API child process evidence')
        reviews.append(hashlib.sha256(raw).hexdigest())
    return reviews


class RequestProfile(Profile):
    def __init__(self, method):
        super().__init__(method)
        self.selector = method.__name__
        self.auth = 0
        self.http = 0
        self.responses = []
        self.children = []
        self.unknown_child = False

    def __call__(self, frame, event, arg):
        super().__call__(frame, event, arg)
        if event not in ('call','return'):
            return
        module, name = frame.f_globals.get('__name__'), frame.f_code.co_name
        if event == 'return':
            if (self.active and module == 'httpx._client' and name == 'send'
                    and arg is not None and len(self.responses) < 206):
                self.responses.append(arg.status_code)
            return
        if frame.f_code is self.method:
            target = getattr(self.owner, 'name', '')
            if (target == os.getenv('XIAOBAI_DB_NAME')
                    and re.fullmatch(r'xiaobai_claim_check_handoff_[a-f0-9]{10}', target)):
                self.database = target.encode()
        if not self.active:
            return
        if module == 'api.auth' and name in ('owner','live_owner','credential'):
            self.auth += 1
        if module == 'httpx._client' and name == 'send':
            self.http += 1
        if module == 'subprocess' and name == '_execute_child':
            args = frame.f_locals.get('args')
            if (not isinstance(args,list) or len(args)!=9 or args[:7] !=
                    [sys.executable,'-m','uvicorn','api.main:app','--host','127.0.0.1','--port']
                    or not isinstance(args[7], str) or not args[7].isdigit() or args[-1]!='--no-access-log' or len(self.children) >= 2):
                self.unknown_child = True
            else:
                self.children.append(frame.f_locals['self'])

    def complete(self):
        if (not self.database or self.active or self.foreign or self.tools or self.methods != 1
                or not 0 < self.assertions <= 100000 or self.unknown_child or self.restore):
            return False
        rejected = [status for status in self.responses if status >= 400]
        if (rejected != REJECTIONS.get(self.selector, []) or self.http > 205
                or len(self.responses) > self.http):
            return False
        if self.selector == 'test_cross_api_retry_does_not_duplicate_original_submission':
            return (len(getattr(self.owner, 'api_log_reviews', [])) == 2
                    and len(self.children) == self.external == 2 and 7 <= self.http <= 205
                    and self.responses == [200,200,201,202,202,200,200]
                    and len({child.pid for child in self.children}) == 2
                    and all(isinstance(child, subprocess.Popen) and child.returncode is not None
                            for child in self.children)
                    and 0 < self.statements <= 100000)
        if self.external or len(self.responses) != self.http:
            return False
        if self.selector in NO_SQL:
            return self.statements == 0 and 0 < self.auth <= 32 and 0 < self.http <= 8
        return 0 < self.statements <= 100000


def wait_for_shutdown(timeout=2.0):
    # TestClient closes its portal before every AnyIO worker has necessarily
    # exited. Keep the profile installed during the bounded drain.
    deadline = time.monotonic() + timeout
    while threading.active_count() != 1:
        pending = [t for t in threading.enumerate() if t is not threading.current_thread()]
        if len(pending) > 64 or not pending or time.monotonic() >= deadline:
            return False
        for thread in pending:
            if thread.ident is None:
                return False
            thread.join(timeout=max(0., deadline - time.monotonic()))
    return True


def install(cls):
    source = Path(sys.modules[cls.__module__].__file__).resolve()
    if (source.parent != Path(__file__).resolve().parent or REVIEWED.get(source.stem) != cls.__name__
            or not issubclass(cls, unittest.TestCase) or cls.run != unittest.TestCase.run):
        raise ValueError('Unreviewed request fixture')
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
        setup(self)
        for key, value in (('XIAOBAI_REDIS_URL', Cache.redis_url),
                           ('XIAOBAI_REDIS_PREFIX', 'case-review:' + uuid.uuid4().hex + ':')):
            prior = os.environ.get(key)
            if prior is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, prior)
            os.environ[key] = value

    def run(self, result=None):
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            return original(self, result)
        selector = self._testMethodName
        scope = dict(case=selector, execution_id=uuid.uuid4().hex)
        proof = RequestProfile(getattr(self, selector))
        previous, count = outcome(result), result.testsRun
        with telemetry.bind(**scope):
            begin = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            try:
                threading.setprofile(proof)
                sys.setprofile(proof)
                returned = original(self, result)
                intact = wait_for_shutdown() and sys.getprofile() is proof and threading.getprofile() is proof
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
            if (not intact or not proof.complete() or threading.active_count() != 1
                    or outcome(result) != previous or result.testsRun != count + 1):
                return returned
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=proof.statements, matched_count=proof.assertions,
                            request_sent=proof.http, resource_count=proof.external, total=proof.auth,
                            rejected_total=sum(status >= 400 for status in proof.responses),
                            response_statuses=proof.responses,
                            child_log_sha256=getattr(self, 'api_log_reviews', [])))
            sources = [{'source_id': 'process_output'}]
            logs = dict(complete=True, sources=sources, phases=['execution'],
                        phase_refs={'execution': [begin,end]}, errors=[])
            route = dict(complete=True, mode='not_applicable', agent_calls=proof.tools,
                         sources=sources, absence_asserted=True,
                         reason='Isolated request or scheduler path, no Agent executor or tool invocation')
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=scope['execution_id']), collection_scope='isolated_process',
                      process_logs=logs, tool_routing=route)))
        return returned

    if cls.__name__ in {'MediaSchedulerSQL','TaskSources','SubmissionBurst'}:
        cls.setUpClass = start
        cls.setUp = prepare
    cls.run = run
