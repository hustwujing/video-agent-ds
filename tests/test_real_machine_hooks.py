"""Collector/hook contract tests only; these are not service or cloud acceptance."""
import io
import json
import unittest
from scripts import real_machine_acceptance as audit
from scripts.real_machine_hooks import DirectToolEvidence


class HookContract(unittest.TestCase):
    def setUp(self):
        self.output=io.StringIO()
        self.case={'selector':'fixture','acceptance_policy':{'schema_version':1,'log_phases':['execution'],
                  'expected_errors':[],'agent_required':False}}

    def collect(self):
        collector=audit.ProcessCollector();collector.add_source('process_output')
        collector.feed('process_output',self.output.getvalue().encode());collector.finish_source('process_output')
        return collector

    def hook(self):
        return DirectToolEvidence('fixture', {'conversation_id':'owned','turn_id':'original'},stream=self.output)

    def complete(self, hook):
        result=hook.call('read_fixture',lambda: 42, lambda value:{'result_category':'fixture_integer','result_count':value})
        for name in audit.REQUIRED_CHECKS:
            def verify():
                self.assertEqual(result,42)
                return {'matched_count':1}
            hook.assertion(name,verify)

    def test_actual_callback_and_assertions_are_bound_to_captured_bytes(self):
        with self.hook() as hook:self.complete(hook)
        collector=self.collect()
        result=audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report(),single_selector=True)
        self.assertEqual(result['status'],'passed',result)
        self.assertEqual(result['observed_tool_events'],2)
        self.case['acceptance_policy']['agent_required']=True
        self.assertEqual(audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report())['status'],'failed')

    def test_direct_call_without_captured_result_category_is_not_accepted(self):
        with self.hook() as hook:self.complete(hook)
        collector=self.collect()
        for row in collector.observations:
            if row['event']=='tool.end':row.pop('result_category')
        result=audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report())
        self.assertEqual(result['status'],'needs_review')
        self.assertIn('direct_tool_result_category_not_collected',result['reasons'])

    def test_callback_failure_never_emits_success_assertion(self):
        with self.assertRaises(AssertionError):
            with self.hook() as hook:
                def fail():self.assertEqual(1,2,'private message must not be persisted')
                hook.assertion('dedicated_tools_first',fail)
        self.assertNotIn('private message',self.output.getvalue())
        collector=self.collect()
        self.assertFalse(any(row['event']=='case.assertion' for row in collector.observations))
        self.assertEqual(audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report())['status'],'failed')

    def test_mcp_rejects_unbound_duplicate_or_unclassified_replies(self):
        with self.hook() as hook:
            hook.call('sandbox.mcp_exchange', lambda: 1,
                      lambda value: dict(result_category='protocol', result_count=value))
            call = hook.calls[0]
            for args in [(dict(call), 1, 0), (call, True, 0), (call, 2, 0),
                         (call, 1, False), (call, 1, 1), (call, 1, 0, 'unexpected'),
                         (call, 1, 1, ''), (call, 1, 1, 'sensitive data')]:
                with self.assertRaises(ValueError):
                    hook.mcp_reply(*args)
            hook.mcp_reply(call, 1, 0)
            with self.assertRaises(ValueError):
                hook.mcp_reply(call, 1, 0)
            self.assertEqual(call['reply_count'], 1)
            self.assertEqual(len(call['observation_refs']), 3)

    def test_missing_assertions_remain_reviewable(self):
        with self.hook() as hook:
            hook.call('read_fixture',lambda: 1,lambda value:{'result_category':'fixture_integer','result_count':value})
        collector=self.collect()
        self.assertEqual(audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report())['status'],'needs_review')

    def test_raw_results_and_requests_never_enter_emitted_records(self):
        with self.hook() as hook:
            value=hook.call('read_fixture',lambda:{'secret':'hidden-credential'},
                           lambda result:{'result_category':'fixture_mapping','result_count':len(result)})
        self.assertEqual(value['secret'],'hidden-credential')
        self.assertNotIn('hidden-credential',self.output.getvalue())

    def test_nested_or_unbounded_metrics_are_rejected(self):
        for counts in ({'prompt':'private'}, {'result_count':2**64}, {'result_count': {'value':1}}):
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                with self.hook() as hook:
                    hook.assertion('dedicated_tools_first',lambda: counts)

    def test_real_error_outside_hook_claim_still_blocks_release(self):
        with self.hook() as hook:self.complete(hook)
        self.output.write(json.dumps({'event':'actual.failed','case':'fixture','error_code':'unexpected','error_phase':'execution'})+'\n')
        collector=self.collect()
        self.assertEqual(audit.evaluate_collected(self.case,collector.claims['fixture'],collector.report())['status'],'failed')


if __name__=='__main__':unittest.main()
