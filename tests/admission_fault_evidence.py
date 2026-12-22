"""Scoped evidence for owned SQL tests, including deliberate queue refusals and child death."""
import json
import logging
import sys
import threading
from unittest.mock import patch
from uuid import uuid4

from admission_fault_catalog import EXPECTED_ERRORS
from credit_case_evidence import CreditEvidence
from scripts.real_machine_acceptance import ProcessCollector
from shared import admission, telemetry
from sql_case_capture import Profile, emit, outcome


class Logs(logging.Handler):
    def __init__(self, scope, rule):
        super().__init__()
        self.collector = ProcessCollector()
        self.collector.add_source('process_output')
        self.scope, self.rule = scope, rule
        self.rejections = []

    def emit(self, record):
        raw = record.getMessage()
        self.collector.feed('process_output', (raw + '\n').encode())
        data = json.loads(raw)
        if (data.get('event') in ('admission.rejected', 'admission.child_exit', 'video_review.request_rejected')
                or data.get('event') == 'job.result.prepared' and data.get('status') == 'failed'):
            if len(self.rejections) >= 32:
                raise AssertionError('Unexpected number of injected failures')
            self.rejections.append(data)

    def errors(self, end):
        self.collector.finish_source('process_output')
        records = [r for r in self.collector.observations if r['signals']]
        rule = self.rule
        if (self.collector.missing or len(records) != len(self.rejections)
                or len(records) != rule['min_count'] or len(records) != rule['max_count']):
            raise AssertionError('Unexpected admission failure count or incomplete collection')
        observed = []
        for row, record in zip(records, self.rejections, strict=True):
            if (row.get('error_code') != rule['code'] or row.get('error_phase') != rule['phase']
                    or row.get('reason') != rule['code'] or row.get('injection_point') != rule['injection_point']
                    or any(record.get(k) != v for k, v in self.scope.items())
                    or any(row['data'].get(k) != v for k, v in rule['expected_data'].items())):
                raise AssertionError('Admission failure or original measurements differ')
            if record['event'] == 'admission.rejected':
                category = 'image_generation' if rule['injection_point'].startswith('test_checkout_media_') else 'dialogue'
                if record['category'] != category:
                    raise AssertionError('Unexpected admission category')
                if rule['code'] == 'queue_count_or_age' and record.get('quota_state') != 'quota_full':
                    raise AssertionError('Contention cannot stand in for a full queue')
                if rule['code'] == 'account_limit' and record.get('personal_tasks') != 1:
                    raise AssertionError('The committed personal counter was not observed')
            if row['data'] != records[0]['data']:
                raise AssertionError('Inconsistent measurements for a single injected fault')
            observed.append(row['sha256'])
        if len(set(observed)) != len(records):
            raise AssertionError('Repeated error observations lack distinct evidence')
        return [dict(code=rule['code'], phase=rule['phase'], count=len(records), reason=records[0]['reason'],
                     data=records[0]['data'], injection_point=rule['injection_point'],
                     recovery_asserted=True, observation_refs=observed, recovery_refs=[end])]


class AdmissionEvidence(CreditEvidence):
    def run(self, result=None):
        selector = self._testMethodName
        sys.stderr.write('\n')
        sys.stderr.flush()
        if selector not in EXPECTED_ERRORS:
            return super().run(result)
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            return super().run(result)
        rule, = EXPECTED_ERRORS[selector]
        scope = dict(case=selector, execution_id=uuid4().hex)
        logs = Logs(scope, rule)
        profile = Profile(getattr(self, selector))
        previous, count = outcome(result), result.testsRun
        event, acquire = telemetry.event, admission._initial_lock
        local = threading.local()

        def observe_lock(*args, **kwargs):
            local.acquired = acquire(*args, **kwargs)
            return local.acquired

        def label(name, **fields):
            if name == 'job.result.prepared' and fields.get('error_code') == 'queue_wait_timeout':
                if (fields.get('status') != 'failed' or fields.get('kind') != 'run_generation'
                        or fields.get('job_id') != self.closing_job):
                    raise AssertionError('Wrong queue expiry evidence')
                fields.update(scope, injection_point=selector)
            if name == 'video_review.request_rejected' and fields.get('error_code') == 'video_review_busy':
                if local.acquired is not False:
                    raise AssertionError('Review timeout not observed')
                fields.update(scope, injection_point=selector, result_count=int(local.acquired))
            if name == 'admission.rejected':
                if fields.get('reason') == 'owner_lock_busy':
                    if local.acquired is not False:
                        raise AssertionError('Owner timeout not observed')
                    fields['result_count'] = int(local.acquired)
                fields.update(scope, injection_point=selector, error_code=fields['reason'], error_phase='admission')
            event(name, **fields)

        telemetry.configure()
        with telemetry.bind(**scope), patch.object(telemetry, 'event', label), patch.object(
                admission, '_initial_lock', observe_lock):
            start = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            telemetry.log.addHandler(logs)
            threading.setprofile(profile)
            try:
                sys.setprofile(profile)
                # The admission profiler replaces CreditEvidence for these selectors.
                returned = super(CreditEvidence, self).run(result)
                intact = sys.getprofile() is profile and threading.getprofile() is profile
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
                telemetry.log.removeHandler(logs)
                logs.close()
            if (not intact or not profile.complete() or threading.active_count() != 1
                    or outcome(result) != previous or result.testsRun != count + 1):
                return returned
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=profile.statements, matched_count=profile.assertions))
            sources = [{'source_id': 'process_output'}]
            phases = dict(complete=True, sources=sources, phases=['execution'],
                          phase_refs={'execution': [start, end]}, errors=logs.errors(end))
            routing = dict(complete=True, mode='not_applicable', sources=sources, absence_asserted=True,
                           agent_calls=profile.tools, reason='Owned SQL admission with profiled participants, no Agent')
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=scope['execution_id']), collection_scope='isolated_process',
                      process_logs=phases, tool_routing=routing)))
        return returned
