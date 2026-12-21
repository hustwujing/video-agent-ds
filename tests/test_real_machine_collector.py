import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from scripts import real_machine_acceptance as audit
from scripts import run_real_machine_cases as runner


class CollectorTests(unittest.TestCase):
    def collector(self):
        collector = audit.ProcessCollector()
        collector.add_source('process_output')
        return collector

    def emit(self, collector, value, source='process_output'):
        raw = (json.dumps(value) + '\n').encode()
        collector.feed(source, raw)
        return hashlib.sha256(raw).hexdigest()

    def fixture(self):
        collector = self.collector()
        phase = self.emit(collector, {'case':'owned', 'event':'case.phase', 'phase':'execution', 'job_id':'original'})
        source={'source_id':'process_output'}
        case={'selector':'owned','acceptance_policy':{'schema_version':1,'log_phases':['execution'],
              'expected_errors':[],'agent_required':False}}
        evidence={'schema_version':1,'collection_scope':'isolated_process','identities':{'job_id':'original'},
            'process_logs':{'complete':True,'sources':[source],'phases':['execution'], 'phase_refs':{'execution':[phase]},'errors':[]},
            'tool_routing':{'complete':True,'sources':[source],'mode':'not_applicable',
                            'agent_calls':0,'reason':'isolated component without Agent', 'absence_asserted':True}}
        return collector, case, evidence

    def test_real_hash_and_claim_source_binding(self):
        collector,case,evidence=self.fixture()
        result=audit.evaluate_collected(case,evidence,collector.report(),single_selector=True)
        self.assertEqual(result['status'],'passed',result)
        evidence['process_logs']['sources']=[{'sha256':'1'*64}]
        self.assertIn('source_not_collected',audit.evaluate_collected(case,evidence,collector.report())['reasons'])

    def test_journal_sequence_preserves_exact_cursor_without_coercion(self):
        collector = self.collector()
        for value in (1, 4096, True, '2', 0, -1, 2**63):
            digest = self.emit(collector, {'event':'tool.start', 'sequence':value})
            observed = collector.observations[-1]
            self.assertEqual(observed['sha256'], digest)
            if type(value) is int and 0 < value <= 2**63-1:
                self.assertEqual(observed['data']['sequence'], value)
            else:
                self.assertNotIn('sequence', observed['data'])

    def test_origin_turn_identity_is_preserved_only_from_original_record(self):
        collector = self.collector()
        for value in ('a' * 32, None, 'unsafe secret value', 'x' * 161):
            record = {'event': 'turn.enqueued', 'turn_id': 'b' * 32}
            record['origin_turn_id'] = value
            digest = self.emit(collector, record)
            observed = collector.observations[-1]
            self.assertEqual(observed['sha256'], digest)
            if value == 'a' * 32:
                self.assertEqual(observed['identities']['origin_turn_id'], value)
            else:
                self.assertNotIn('origin_turn_id', observed['identities'])
        self.emit(collector, {'event': 'turn.enqueued', 'turn_id': 'b' * 32})
        self.assertNotIn('origin_turn_id', collector.observations[-1]['identities'])

    def test_observed_failure_overrides_self_reported_success(self):
        collector,case,evidence=self.fixture()
        self.emit(collector,{'case':'owned','event':'provider.submit.end','error_code':'unknown_failure','error_phase':'submission'})
        result=audit.evaluate_collected(case,evidence,collector.report(),single_selector=True)
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['observed_errors'],1)

    def test_structured_http_tool_exit_and_plain_error_signals(self):
        collector=self.collector()
        for value in ({'http_status':503},{'isError':True},{'exit_code':9},{'level':'ERROR'}, {'event':'sandbox.failed'}, {'event':'http.server.end','status':503},
                      {'event':'tool.result','result':{'isError':True}}, {'event':'provider.submit.end','status':'unknown'},
                      {'error':{'code':'owned_failure','phase':'execution'}}):
            self.emit(collector,value)
        collector.feed('process_output',b'Traceback (most recent call last):\n')
        self.assertEqual(len(collector.report()['observations']),10)

    def test_admission_aggregation_uses_only_exact_capacity_counts(self):
        collector=self.collector()
        base={'event':'http.admission.rejected','status_counts':{'503':7},
              'rejection_counts':{'submit.rate':7},'window_seconds':5.01}
        self.emit(collector,base)
        observed=collector.observations[-1]
        self.assertEqual(observed['error_code'],'http_admission_rejected')
        self.assertEqual(observed['data']['rejected_total'],7)
        self.assertEqual(observed['data']['rejection_submit_rate'],7)
        self.assertEqual(observed['data']['window_ms'],5010)
        for changed in ({'rejection_counts':{'submit.database_unavailable':7}},
                        {'rejection_counts':{'submit.rate':6}}, {'status_counts':{'500':7}},
                        {'rejection_counts':{'submit.rate':True}}):
            self.emit(collector,{**base,**changed})
            self.assertNotIn('error_code',collector.observations[-1])
            self.assertTrue(collector.observations[-1]['signals'])

    def test_queue_rejection_requires_exact_request_and_complete_503_pair(self):
        base={'trace_id':'a'*32,'request_id':'b'*32}
        admission={**base,'event':'admission.rejected','category':'dialogue','reason':'queue_count_or_age','total':3,'limit':3}
        response={**base,'event':'http.server.end','method':'POST','route':'/api/conversations/{cid}/messages',
                  'status':503,'timing_scope':'http_response','response_complete':True,'client_disconnected':False}
        for reverse in (False,True):
            collector=self.collector()
            for row in ([response,admission] if reverse else [admission,response]):self.emit(collector,row)
            rows=collector.report()['observations']
            self.assertFalse(collector.report()['missing'])
            self.assertTrue(all(row['error_code']=='queue_admission_rejected' for row in rows))
            self.assertEqual(rows[0]['related_observation_ref'],rows[1]['sha256'])
            self.emit(collector,response)
            self.assertIn('ambiguous_queue_rejection_pair',collector.report()['missing'])
            self.assertTrue(all('error_code' not in row for row in collector.observations))
        for changed in ({'request_id':'c'*32},{'response_complete':False},{'route':'/api/login'},
                        {'status':500},{'client_disconnected':True}):
            collector=self.collector();self.emit(collector,admission);self.emit(collector,{**response,**changed})
            self.assertTrue(all('error_code' not in row for row in collector.observations))
            self.assertIn('unpaired_queue_admission_rejection',collector.report()['missing'])

    def test_quota_snapshot_needs_explicit_busy_or_full_decision(self):
        base = dict(trace_id='c'*32, request_id='d'*32)
        for total, detail, valid in [(0, 'quota_full_or_busy', True), (2, 'quota_full_or_busy', True),
                                     (4, 'quota_full_or_busy', True), (5, 'quota_full_or_busy', False),
                                     (2, 'queue_age', False), (4, None, False)]:
            collector = self.collector()
            self.emit(collector, dict(base, event='admission.rejected', category='dialogue',
                                      reason='queue_count_or_age', total=total, limit=4, detail=detail))
            self.emit(collector, dict(base, event='http.server.end', method='POST',
                                      route='/api/conversations/{cid}/messages', status=503,
                                      timing_scope='http_response', response_complete=True,
                                      client_disconnected=False))
            admission, response = collector.report()['observations']
            self.assertEqual(admission['data']['total'], total)
            self.assertEqual(admission['data'].get('quota_full_or_busy') == 1, valid)
            self.assertEqual(admission['related_observation_ref'], response['sha256'])

    def test_sensitive_body_and_reason_are_not_persisted(self):
        collector=self.collector()
        self.emit(collector,{'event':'mcp.end','operation':'read_file','error_code':'bad',
            'reason':'token=very-secret-value', 'body':'private reasoning and user text', 'prompt':'secret prompt'})
        public=json.dumps(collector.report())
        for value in ('very-secret-value','private reasoning','secret prompt'): self.assertNotIn(value,public)
        self.assertIn('REDACTED',public)
        output=audit.safe_output('{"case":"owned","passed":true,"prompt":"private text"}\nsecret raw log\n')
        self.assertEqual(json.loads(output),{'case':'owned','passed':True})

    def test_oversized_and_malformed_records_mark_incomplete(self):
        collector=self.collector()
        collector.feed('process_output',b'x'*(audit.MAX_RECORD_BYTES+1)+b'\n{invalid}\n')
        report=collector.report()
        self.assertFalse(report['sources'][0]['complete'])
        self.assertEqual(set(report['missing']),{'oversized_log_record','malformed_structured_log'})

    def test_chunk_boundaries_preserve_actual_line_digest(self):
        collector=self.collector()
        raw=b'{"event":"mcp.end","error_code":"failure"}\n'
        for byte in raw: collector.feed('process_output',bytes([byte]))
        report=collector.report()
        self.assertEqual(report['sources'][0]['sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual(report['observations'][0]['sha256'],hashlib.sha256(raw).hexdigest())

    def test_error_in_discarded_middle_still_observed(self):
        collector=self.collector()
        result=runner.capture([sys.executable,'-c',
            "print('x'*10000); print('{\"event\":\"mcp.end\",\"error_code\":\"bad\"}'); print('y'*10000)"],
            os.environ.copy(),timeout=3,output_limit=4096,collector=collector)
        self.assertNotIn('error_code',result['output'])
        self.assertEqual(collector.report()['observations'][0]['error_code'],'bad')
        self.assertFalse(result['output_complete'])

    def test_unittest_partial_prefix_does_not_hide_structured_error(self):
        collector=self.collector()
        raw=b'test_owned (__main__.Owned.test_owned) ... {"event":"actual.failed","error_code":"owned_failure"}\n'
        collector.feed('process_output',raw)
        observation=collector.report()['observations'][0]
        self.assertEqual(observation['error_code'],'owned_failure')
        self.assertEqual(observation['sha256'],hashlib.sha256(raw).hexdigest())

    def test_shared_output_does_not_guess_error_ownership(self):
        collector,case,evidence=self.fixture()
        self.emit(collector,{'event':'mcp.end','error_code':'bad','job_id':'other'})
        result=audit.evaluate_collected(case,evidence,collector.report())
        self.assertEqual(result['status'],'needs_review')
        self.assertIn('unattributed_process_errors',result['reasons'])

    def test_registered_other_case_fault_requires_matching_runner_scope(self):
        collector,case,evidence=self.fixture()
        self.emit(collector,{'case':'other_case','event':'provider.failed','error_code':'expected_elsewhere','job_id':'other_job'})
        report=collector.report()
        self.assertEqual(audit.evaluate_collected(case,evidence,report)['status'],'needs_review')
        report['case_scopes']={'other_case':{'job_id':'other_job'}}
        self.assertEqual(audit.evaluate_collected(case,evidence,report)['status'],'passed')
        report['case_scopes']['other_case']['job_id']='different_original'
        self.assertEqual(audit.evaluate_collected(case,evidence,report)['status'],'needs_review')

    def test_tool_path_requires_original_identity_and_result(self):
        collector,case,evidence=self.fixture()
        ref=self.emit(collector,{'event':'mcp.end','operation':'owned_tool','job_id':'original','call_id':'call','outcome':'completed'})
        case['acceptance_policy']['agent_required']=True
        evidence['tool_routing'].update(mode='agent',calls=[{'id':'call','name':'owned_tool','outcome':'completed',
            'job_id':'original','observation_ref':ref}],checks={name:{'passed':True,'evidence':'original receipt',
            'observation_refs':[ref]} for name in audit.REQUIRED_CHECKS})
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'needs_review')
        for name in audit.REQUIRED_CHECKS:
            assertion = self.emit(collector, {'event':'case.assertion','operation':name,'outcome':'passed',
                'job_id':'original','submit_count':1})
            evidence['tool_routing']['checks'][name]['observation_refs'].append(assertion)
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'passed')
        evidence['tool_routing']['calls'][0]['job_id']='replacement'
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'needs_review')

    def test_malformed_source_reference_stays_reviewable(self):
        collector,case,evidence=self.fixture()
        evidence['process_logs']['sources']=[{'source_id':[]}]
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'needs_review')

    def test_no_agent_claim_cannot_hide_mcp_calls(self):
        collector,case,evidence=self.fixture()
        self.emit(collector,{'case':'owned','event':'mcp.start','operation':'run_sandbox_task'})
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'failed')

    def test_exact_injected_fault_requires_observed_data_and_recovery(self):
        collector,case,evidence=self.fixture()
        error=self.emit(collector,{'case':'owned','event':'provider.failed','error_code':'injected',
            'error_phase':'execution','reason':'owned deadline','timeout_ms':20,'injection_point':'provider_wait'})
        recovery=self.emit(collector,{'case':'owned','event':'case.recovered','job_id':'original','outcome':'completed'})
        case['acceptance_policy']['expected_errors']=[{'code':'injected','phase':'execution','max_count':1,
            'injection_point':'provider_wait','expected_data':{'timeout_ms':20}}]
        evidence['process_logs']['errors']=[{'code':'injected','phase':'execution','count':1,
            'reason':'owned deadline','data':{'timeout_ms':20},'recovery_asserted':True,
            'observation_refs':[error],'recovery_refs':[recovery]}]
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'passed')
        evidence['process_logs']['errors'][0]['data']['timeout_ms']=30
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'needs_review')

    def test_each_failure_stage_must_match_its_own_actual_numbers(self):
        collector,case,evidence=self.fixture()
        recovery=self.emit(collector,{'case':'owned','event':'case.recovered','job_id':'original','outcome':'completed'})
        errors=[]
        for event,data in [('storage.failed',{'actual_bytes':23}),('storage.cleanup.failed',{'resource_count':0})]:
            ref=self.emit(collector,{'case':'owned','event':event,'error_code':'injected',
                'error_phase':'storage','reason':'owned_missing_object','injection_point':'missing_object',**data})
            errors.append({'code':'injected','phase':'storage','count':1,'reason':'owned_missing_object','data':data,
                'injection_point':'missing_object','recovery_asserted':True,'observation_refs':[ref],'recovery_refs':[recovery]})
        evidence['process_logs']['errors']=errors
        rule={'code':'injected','phase':'storage','min_count':2,'max_count':2,'injection_point':'missing_object',
              'expected_data_by_event':{'storage.failed':{'actual_bytes':23},'storage.cleanup.failed':{'resource_count':0}}}
        case['acceptance_policy']['expected_errors']=[rule]
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'passed')
        rule['required_sample_by_event'] = {'storage.failed': {'actual_bytes': 24}}
        self.assertIn('required_fault_sample_not_observed',
                      audit.evaluate_collected(case,evidence,collector.report())['reasons'])
        rule['required_sample_by_event']['storage.failed']['actual_bytes'] = 23
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'passed')
        rule['expected_data_by_event']['storage.cleanup.failed']['resource_count']=1
        self.assertEqual(audit.evaluate_collected(case,evidence,collector.report())['status'],'needs_review')

    def test_file_cursor_excludes_old_errors_and_detects_rotation(self):
        with tempfile.TemporaryDirectory(dir=runner.ROOT/'.data') as directory:
            path=Path(directory)/'service.log'
            path.write_text('{"event":"old.failed"}\n')
            collector=self.collector(); files=audit.FileLogCapture([path],collector)
            with path.open('a') as out: out.write('{"event":"mcp.end","operation":"read_file"}\n')
            files.finish()
            report=collector.report()
            self.assertEqual([row['event'] for row in report['observations']],['mcp.end'])
            source=report['sources'][1]
            self.assertTrue(source['complete']); self.assertGreater(source['start_offset'],0)
            collector=self.collector(); files=audit.FileLogCapture([path],collector)
            path.rename(Path(directory)/'rotated'); path.write_text('replacement\n')
            files.finish()
            self.assertFalse(collector.report()['sources'][1]['complete'])

    def test_copytruncate_and_symlink_never_report_complete(self):
        with tempfile.TemporaryDirectory(dir=runner.ROOT/'.data') as directory:
            path=Path(directory)/'service.log'; path.write_text('previous\n')
            collector=self.collector(); files=audit.FileLogCapture([path],collector)
            path.write_text('replacement and longer\n'); files.finish()
            self.assertFalse(collector.report()['sources'][1]['complete'])
            link=Path(directory)/'link';link.symlink_to(path)
            collector=self.collector();files=audit.FileLogCapture([link],collector);files.finish()
            self.assertIn('unreadable_service_log',collector.report()['missing'])

    def test_duplicate_claims_and_missing_hooks_remain_review(self):
        collector,case,evidence=self.fixture()
        for _ in range(2): self.emit(collector,{'case':'owned','acceptance':evidence})
        self.assertIsNone(collector.claims['owned'])
        self.assertEqual(audit.evaluate_collected(case,None,collector.report())['status'],'needs_review')

    def test_runner_keeps_observed_failure_and_omits_private_report_body(self):
        from unittest.mock import patch
        case={'id':'owned','selector':'owned','acceptance_policy':{'schema_version':1,
              'log_phases':['execution'],'expected_errors':[],'agent_required':False}}
        unit={'command':'fixture.py','args':[],'case_ids':['owned'],'cases':[case],'execution_class':'parallel'}
        code='import json; print(json.dumps({"event":"mcp.end","error_code":"bad","body":"private prompt"})); print(json.dumps({"case":"owned","passed":True,"text":"private answer"}))'
        with patch.object(runner,'command_argv',return_value=[sys.executable,'-c',code]):
            _, result=runner.run_unit('fixture',unit,os.environ.copy(),timeout=3,output_limit=4096)
        self.assertTrue(result['passed'])
        self.assertFalse(result['release_ready'])
        self.assertEqual(result['acceptance']['owned']['status'],'failed')
        self.assertTrue(runner.selector_result('owned',result))
        # argv is configured suite code here, not an actual log; inspect persisted output and collection.
        public=json.dumps({'output':result['output'],'collection':result['collection']})
        self.assertNotIn('private prompt',public);self.assertNotIn('private answer',public)

    def test_real_process_exit_is_independent_of_self_reported_verdict(self):
        collector,case,evidence=self.fixture()
        collection={**collector.report(),'process_exit_code':7}
        self.assertEqual(audit.evaluate_collected(case,evidence,collection)['status'],'failed')


if __name__=='__main__':unittest.main()
