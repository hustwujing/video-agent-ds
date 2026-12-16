"""Persist injected sandbox failures in owned isolated MySQL; no paid calls."""
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import check_provider_deletion as fixtures
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, media, media_queue, sandbox_issues, telemetry
from shared.errors import media_failure
from test_sandbox_failure_semantics import worker


class SandboxFailurePersistence(unittest.TestCase):
    setUp = fixtures.ProviderDeletion.setUp
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def test_original_failure_survives_persistence_cancellation_and_stale_completion(self):
        code, cancel, expected = 'model_outcome_unknown', True, 'failed'
        job, _ = self.fixture(state=None, running=True)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='agent_edit',phase='executing',"
                        "cancel_requested=IF(%s,NOW(6),NULL) WHERE id=%s", (cancel, job['id']))
            cur.execute('INSERT INTO sandbox_agent_jobs(job_id) VALUES(%s)', (job['id'],))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s', (job['id'],))
            job = cur.fetchone()
            media_queue.enqueue(cur, job)
        reason = sandbox_issues.public({'code': code})
        value = {'ok': False, 'status': 'failed', 'failure_reason': reason}
        failure = media_failure(value, 'agent_edit')
        result = worker.completion_result(value, 'agent_edit', Path('/owned'), failure)
        original_event = telemetry.event
        def observed_event(name, **fields):
            if name == 'job.result.prepared' and fields.get('job_id') == job['id'] and fields.get('status') == expected:
                with telemetry.bind(error_code=code, error_phase=reason['phase'],
                                    injection_point='sandbox_unknown_cancel', expected_count=1,
                                    reason='injected_unknown_retained_on_cancellation'):
                    return original_event(name, **fields)
            return original_event(name, **fields)
        cache = Mock()
        with patch.object(telemetry, 'event', observed_event), patch('shared.priority_cache.live_state.client', return_value=cache), DirectToolEvidence(self._testMethodName, {
            'conversation_id': job['conversation_id'], 'job_id': job['id'],
        }) as evidence:
            def persist():
                self.assertEqual(media.finish(job, result=result, failed=True, revision=0), expected)
                with self.assertRaises(db.LeaseLost):
                    media.finish(job, result=result, failed=True, revision=0)
                with db.tx() as cur:
                    cur.execute('SELECT status,result FROM media_jobs WHERE id=%s', (job['id'],))
                    saved = cur.fetchone()
                    cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                                "AND kind=%s ORDER BY seq LIMIT 3", (job['conversation_id'], 'job.'+expected))
                    events = cur.fetchall()
                    cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='media' "
                                "ORDER BY sequence_id LIMIT 3", (job['conversation_id'],))
                    continuations = cur.fetchall()
                return saved, events, continuations
            saved, events, continuations = evidence.call('persist_sandbox_failure', persist,
                lambda rows: {'result_category': 'original_failure_read_back', 'result_count': len(rows)})
            def semantics():
                self.assertEqual(saved['status'], expected)
                for payload in (db.decode(saved['result']),
                                db.decode(events[0]['payload'])['result'],
                                db.decode(continuations[0]['payload'])['result']):
                    self.assertEqual(payload['error'], failure.public())
                return {'matched_count': 3}
            def unique():
                self.assertEqual(len(events), 1)
                self.assertEqual(len(continuations), 1)
                return {'result_count': 1}
            def identity():
                for row in events + continuations:
                    self.assertEqual(db.decode(row['payload'])['job_id'], job['id'])
                return {'matched_count': 2}
            evidence.assertion('dedicated_tools_first', semantics)
            evidence.assertion('no_duplicate_side_effects', unique)
            evidence.assertion('original_identity_preserved', identity)


if __name__ == '__main__':
    unittest.main(verbosity=2)
