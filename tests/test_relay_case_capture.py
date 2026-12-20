"""Negative controls for loopback model request identity and ledger evidence."""
import unittest
from types import SimpleNamespace
from relay_case_capture import RelayProfile, PRECONNECT, RACE


class RelayObservation(unittest.TestCase):
    def profile(self, selector):
        p = RelayProfile(self.profile)
        p.selector = selector
        p.database = b'xiaobai_claim_check_provider_delete_1234567890'
        p.methods = p.assertions = p.statements = 1
        p.operations['relay'] = 1
        p.rows = [('original','rejected')]
        return p

    def test_no_preconnect_post_and_unknown_identity_mismatch(self):
        p = self.profile(PRECONNECT)
        self.assertTrue(p.complete())
        observer = SimpleNamespace(complete=lambda:True, models={'original'},transport_ids=['original'])
        self.assertTrue(p.verified_faults(observer))
        observer.transport_ids.append('another')
        self.assertFalse(p.verified_faults(observer))
        p.posted.append('original')
        self.assertFalse(p.complete())

    def test_cross_process_gateway_requires_only_one_original_send(self):
        p = self.profile(RACE)
        p.gateway = True
        p.owner = SimpleNamespace(submissions=1, identities=['original'])
        p.rows = [('original','unknown')]
        p.posted = ['original']
        p.external = 1
        p.children = [('gateway',SimpleNamespace(returncode=-15))]
        self.assertTrue(p.complete())
        p.posted.append('duplicate')
        self.assertFalse(p.complete())
        p.posted = ['other']
        self.assertFalse(p.complete())

    def test_fault_counts_bind_fields_to_the_original_event(self):
        from background_faults import rules
        selector = 'test_partial_stream_without_message_stop_remains_unknown'
        policy = rules('check_director_model_relay',selector)[0]
        self.assertEqual((policy['min_count'],policy['max_count']),(2,2))
        self.assertEqual(policy['expected_data_by_event'],{
            'director.model_result':dict(failed_count=1,model_completed=False),
            'model.http.end':dict(failed_count=1,status=200)})
        policy = rules('check_activity_refresh','test_session_dependency_failure_is_distinct_from_login_expiry')[0]
        self.assertEqual(policy['expected_data_by_event'],{
            'state.read.unavailable':dict(failed_count=1),
            'http.server.end':dict(failed_count=1,status=503)})
