"""Admission evidence must be specific to this request and owned session."""
import json
import unittest

from scripts import message_rejections as policy
from scripts.real_machine_acceptance import ProcessCollector


class MessageRejections(unittest.TestCase):
    def collect(self, selector, *, change=None, omit_limit=False, repeat=False):
        status, point = policy.CASES[selector]
        ids = dict(trace_id='a'*32, request_id='b'*32)
        service = 'service_log_0'
        collector = ProcessCollector()
        for source in (service, 'process_output'):
            collector.add_source(source)

        def emit(source, **row):
            collector.feed(source, (json.dumps(row)+'\n').encode())

        if status == 429 and not omit_limit:
            emit(service, **ids, event='admission.rejected', service='api', category='dialogue',
                 reason='account_limit', personal_tasks=10, limit=10)
        end = dict(ids, event='http.server.end', service='api', method='POST', conversation_id='original',
                   route='/api/conversations/{cid}/messages', timing_scope='http_response',
                   response_complete=True, client_disconnected=False, status=status)
        end.update(change or {})
        emit(service, **end)
        if repeat:
            emit(service, **end)
        emit('process_output', **ids, case=selector, event='case.assertion', phase='submission',
             conversation_id='original', operation=point, outcome='passed',
             expected_count=status, submit_count=10 if status == 429 else 1)
        for source in (service, 'process_output'):
            collector.finish_source(source)
        return collector.report()['observations']

    def test_exact_receipt(self):
        for case in policy.CASES:
            rows = self.collect(case)
            bound = policy.bind(case, 'original', rows)
            self.assertEqual({r['error_code'] for r in bound.values()}, {r['code'] for r in policy.rules(case)})
            self.assertFalse(policy.bind(case, 'another', rows))
            self.assertFalse(policy.bind(case, 'original', rows + [rows[-1]]))
            self.assertFalse(policy.bind(case, 'original', self.collect(case, repeat=True)))
            self.assertFalse(any('error_code' in row for row in rows))

    def test_structured_owner_rejection_must_match_the_same_reason(self):
        case = 'user_rapid_burst_capacity'
        fields = dict(error_code='queue_owner_full', error_phase='admission', side_effect_state='none', retryable=True)
        self.assertEqual(len(policy.bind(case, 'original', self.collect(case, change=fields))), 2)
        for key, value in [('error_code','queue_busy'), ('error_phase','input_validation'), ('retryable',False)]:
            self.assertFalse(policy.bind(case,'original',self.collect(case,change={**fields,key:value})))

    def test_unrelated_and_partial_rejections(self):
        for case in policy.CASES:
            for change in (dict(trace_id='0'*32), dict(request_id='0'*32), dict(conversation_id='foreign'),
                           dict(level='ERROR'), dict(route='/elsewhere'), dict(status=503),
                           dict(service='dsh'), dict(client_disconnected=True), dict(response_complete=False)):
                self.assertFalse(policy.bind(case, 'original', self.collect(case, change=change)))
        case = 'user_rapid_burst_capacity'
        self.assertFalse(policy.bind(case, 'original', self.collect(case, omit_limit=True)))
        for change in (dict(source_id='service_log_1'), dict(personal_tasks=9), dict(line=3)):
            rows = self.collect(case)
            rows[0].update(change)
            self.assertFalse(policy.bind(case, 'original', rows))
