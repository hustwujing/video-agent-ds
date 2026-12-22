"""Expansion receipts must fail closed on wrong paths and omitted fault events."""
import json
import logging
import unittest

from expansion_capture import ExpansionProfile, Observe, install


class ExpansionEvidence(unittest.TestCase):
    def test_reject_other_fixtures(self):
        with self.assertRaises(ValueError):
            install(type('BossMediaCases', (unittest.TestCase,), {}))

    def test_owned_copies_and_original_file_operations_are_both_required(self):
        def test_download_digest_mismatch_is_rejected(self):
            pass
        proof = ExpansionProfile(test_download_digest_mismatch_is_rejected.__get__(self))
        proof.database = b'xiaobai_claim_check_expand_test'
        proof.methods = proof.assertions = 1
        proof.objects.update(put=1, get=1)
        self.assertFalse(proof.complete())
        proof.copies.update(copy_local=1, get=2)
        self.assertFalse(proof.complete())
        proof.objects['get'] += 1
        self.assertTrue(proof.complete())
        proof.copies['get'] += 1
        self.assertFalse(proof.complete())
        proof.copies['get'] -= 1
        proof.foreign = True
        self.assertFalse(proof.complete())
        proof.foreign = False
        proof.tools = 1
        self.assertFalse(proof.complete())

    def test_redis_notifications_require_both_original_failures(self):
        name = 'test_redis_publish_failure_does_not_rollback_accepted_turn'
        self.original_conversation = 'original'
        first = 'redis.turn_ready.publish_failed'
        second = 'redis.turn_ready.event_publish_failed'

        def check(events, cid='original'):
            hook = Observe(name, 'attempt')
            try:
                for event in events:
                    raw = json.dumps(dict(case=name, execution_id='attempt', event=event,
                        error_code='wake_publish_failed', error_phase='notification', retry_limit=0,
                        reason='wake_publish_failed', error_type='ConnectionError', conversation_id=cid,
                        injection_point=name))
                    hook.emit(logging.LogRecord('test', logging.WARNING, '', 1, raw, (), None))
                return hook.checked(self, 'end')
            finally:
                hook.close()

        self.assertEqual(len(check([first, second])), 2)
        for events in ([], [first], [first, first], [second, first, second]):
            with self.assertRaises(AssertionError):
                check(events)
        with self.assertRaises(AssertionError):
            check([first, second], 'other')
