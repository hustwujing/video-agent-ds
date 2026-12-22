"""Selector-bound evidence for the isolated expansion suites."""
from collections import Counter
import json
import logging
from pathlib import Path
import sys
import threading
import unittest
import uuid

from scripts.real_machine_acceptance import ProcessCollector
from shared import telemetry
from sql_case_capture import Profile, emit, outcome

# Existing direct-tool and Milvus hooks have stronger, dedicated policies.
DEDICATED = {
    'test_two_indexers_and_real_milvus_candidate_publish',
    'test_approval_active_limit_returns_actionable_error',
    'test_candidate_requires_later_user_turn_and_cancel_releases_it',
    'test_side_effect_free_parameter_error_corrects_in_same_turn',
}
FAULTS = {
    'test_terminal_job_event_carries_structured_reference':
        ('sandbox_capabilities_failed', 'sandbox_capabilities', ['sandbox.preparation_retried'], {'attempt': 1}),
    'test_missing_object_does_not_create_partial_target':
        ('stored_file_missing', 'storage_read', ['object.access_failed'], {'path_exists': False}),
    'test_redis_publish_failure_does_not_rollback_accepted_turn':
        ('wake_publish_failed', 'notification',
         ['redis.turn_ready.publish_failed', 'redis.turn_ready.event_publish_failed'], {'retry_limit': 0}),
}
LOCAL_OPERATIONS = {
    'test_cache_state_corruption_is_quarantined_and_rebuilt': ('shared.material_cache', 'initialize'),
    'test_data_disk_budget_failure_is_user_actionable': ('shared.storage_budget', 'require_space'),
    'test_search_backend_failure_maps_to_friendly_503': ('api.materials', 'listing'),
    'test_parent_path_is_rejected_as_unsafe': ('shared.materials', 'safe_name'),
    'test_duplicate_search_document_identifies_conflict': ('shared.materials', 'search_projection'),
    'test_other_owner_update_is_denied_with_uploader_guidance': ('shared.materials', 'authorize_update'),
}
OBJECT_CALLS = {
    'test_object_round_trip_preserves_bytes': (1, 1),
    'test_same_content_uses_same_immutable_object_key': (2, 0),
    'test_missing_object_does_not_create_partial_target': (0, 1),
    'test_download_digest_mismatch_is_rejected': (1, 2),
    'test_preview_and_original_namespaces_remain_distinct': (2, 0),
}


class ExpansionProfile(Profile):
    def __init__(self, method):
        super().__init__(method)
        self.selector = method.__name__
        self.local = LOCAL_OPERATIONS.get(self.selector)
        if not self.local and type(self.owner).__name__ == 'InvalidMaterialCases':
            self.local = ('shared.materials', 'prepare_upload')
        self.local_calls = 0
        self.copies = Counter()
        self.objects = Counter()

    def __call__(self, frame, event, arg):
        super().__call__(frame, event, arg)
        if not self.active or event != 'call':
            return
        module, name = frame.f_globals.get('__name__'), frame.f_code.co_name
        if self.local == (module, name):
            self.local_calls += 1
        if module == 'shared.objects' and name in ('put', 'get'):
            store = frame.f_locals['self']
            if self.selector in OBJECT_CALLS and (store.bucket is not None or store.local != self.owner.files):
                self.foreign = True
            self.objects[name] += 1
        if (self.selector in OBJECT_CALLS and module == 'shutil' and name == 'copyfile'
                and frame.f_back.f_globals.get('__name__') == 'shared.objects'):
            operation = frame.f_back.f_code.co_name
            key = 'src' if operation == 'get' else 'dst'
            if not Path(frame.f_locals[key]).is_relative_to(self.owner.files):
                self.foreign = True
            self.copies[operation] += 1

    def complete(self):
        if self.local is None and self.selector not in OBJECT_CALLS:
            return super().complete()
        if (not self.database or self.foreign or self.active or self.methods != 1
                or not 0 < self.assertions <= 100000 or self.tools or self.external):
            return False
        if self.local:
            return 0 < self.local_calls <= 16
        puts, gets = OBJECT_CALLS[self.selector]
        # The second content-identical put must hit the existing immutable file.
        writes = 1 if self.selector == 'test_same_content_uses_same_immutable_object_key' else puts
        return (self.objects == Counter(put=puts, get=gets)
                and self.copies == Counter(copy_local=writes, get=gets))


class Observe(logging.Handler):
    def __init__(self, selector, execution):
        super().__init__()
        self.selector = selector
        self.execution = execution
        self.collector = ProcessCollector()
        self.collector.add_source('process_output')
        self.events = []

    def emit(self, record):
        raw = record.getMessage()
        self.collector.feed('process_output', (raw + '\n').encode())
        if self.selector in FAULTS and len(self.events) < 8:
            item = json.loads(raw)
            if item.get('event') in FAULTS[self.selector][2]:
                self.events.append(item)

    def checked(self, owner, recovery):
        self.collector.finish_source('process_output')
        signals = [x for x in self.collector.observations if x['signals']]
        if self.selector not in FAULTS:
            if signals:
                raise AssertionError('Unexpected process failure during expansion')
            return []
        code, phase, events, data = FAULTS[self.selector]
        if (self.collector.missing or Counter(x['event'] for x in signals) != Counter(events)
                or Counter(x['event'] for x in self.events) != Counter(events)):
            raise AssertionError('Unexpected expansion fault sequence')
        errors = []
        for row, raw in zip(signals, self.events):
            if (raw.get('case') != self.selector or raw.get('execution_id') != self.execution
                    or row.get('injection_point') != self.selector or row.get('error_phase') != phase
                    or row.get('error_code') != code or row.get('reason') != code
                    or any(row['data'].get(k) != v for k, v in data.items())):
                raise AssertionError('Fault measurements did not match the injection')
            if code == 'stored_file_missing' and (raw.get('error_type') != 'FileNotFoundError'
                    or raw.get('http_status') is not None or raw.get('path_exists') is not False):
                raise AssertionError('Missing file must originate in the owned directory')
            if code == 'wake_publish_failed' and (raw.get('error_type') != 'ConnectionError'
                    or raw.get('conversation_id') != owner.original_conversation):
                raise AssertionError('Redis failure did not match original enqueue')
            if code == 'sandbox_capabilities_failed' and (raw.get('job_id') != owner.retry_job
                    or raw.get('sandbox_id') != 'sandbox-first'):
                raise AssertionError('Sandbox recovery has another identity')
            errors.append(dict(code=code, phase=phase, count=1, reason=row['reason'], data=row['data'],
                               injection_point=self.selector, recovery_asserted=True,
                               observation_refs=[row['sha256']], recovery_refs=[recovery]))
        return errors


def install(cls):
    reviewed = {'NormalComplexCases', 'MultiInstanceCases', 'SSEExpansionCases',
                'MaterialVersionCases', 'ReferenceWorkflowCases', 'BossMediaCases',
                'PressureExpansionCases', 'DependencyFailureCases', 'InvalidMaterialCases'}
    source = Path(sys.modules[cls.__module__].__file__).resolve()
    if (source != Path(__file__).with_name('check_real_machine_expansion.py').resolve()
            or cls.__name__ not in reviewed or cls.run != unittest.TestCase.run):
        raise ValueError('Not a reviewed expansion class')

    original = cls.run

    def run(self, result=None):
        selector = self._testMethodName
        if (selector in DEDICATED or result is None or sys.getprofile()
                or threading.getprofile() or threading.active_count() != 1):
            return original(self, result)
        execution = uuid.uuid4().hex
        scope = dict(case=selector, execution_id=execution)
        proof = ExpansionProfile(getattr(self, selector))
        faults = Observe(selector, execution)
        previous, count = outcome(result), result.testsRun
        telemetry.configure()
        with telemetry.bind(**scope):
            begin = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            telemetry.log.addHandler(faults)
            try:
                threading.setprofile(proof)
                sys.setprofile(proof)
                returned = original(self, result)
                intact = sys.getprofile() is proof and threading.getprofile() is proof
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
                telemetry.log.removeHandler(faults)
                faults.close()
            if (not intact or not proof.complete() or threading.active_count() != 1
                    or outcome(result) != previous or result.testsRun != count + 1):
                return returned
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=proof.statements, matched_count=proof.assertions,
                            resource_count=proof.local_calls + sum(proof.objects.values()),
                            file_copy_count=sum(proof.copies.values())))
            sources = [{'source_id': 'process_output'}]
            logs = dict(complete=True, sources=sources, phases=['execution'],
                        phase_refs={'execution': [begin, end]}, errors=faults.checked(self, end))
            route = dict(complete=True, mode='not_applicable', agent_calls=proof.tools,
                         sources=sources, absence_asserted=True,
                         reason='Isolated fixture with observed SQL, local validation or owned file operations and no Agent invocation')
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=execution), collection_scope='isolated_process',
                      process_logs=logs, tool_routing=route)))
        return returned

    cls.run = run
