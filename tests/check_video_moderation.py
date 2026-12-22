"""Direct SQL host and immutable video inputs with controlled provider HTTP responses."""
from dataclasses import replace
import json
import unittest

from provider_outcome_evidence import DirectOutcomes, provider_evidence, tx
from check_direct_execution import takeover
from shared import db, direct_execution as host, direct_snapshot
from shared.errors import OperationError

POLICY = dict(code='content_policy_violation', message='private upstream reason')
ORIGINAL = 'owned-task'


class VideoModeration(DirectOutcomes):
    def accepted(self):
        e = self.fixture()
        self.assertEqual(self.step(e, dict(id=ORIGINAL)).attempt.state, 'accepted')
        return e

    def terminal(self, e):
        failure = self.step(e, dict(id=ORIGINAL, status='failed', error=POLICY), phase='execution')
        self.assertEqual(failure.attempt.state, 'failed')
        incident = failure.attempt.incident
        self.assertEqual((incident.failure().code, incident.failure().side_effect_state),
                         ('provider_content_rejected', 'accepted'))
        self.assertNotIn(ORIGINAL, json.dumps(incident.public()))
        self.assertEqual(self.step(e).receipt.reason, 'provider_failed')
        row = self.read(e)
        self.assertEqual((row['task_id'], row['state'], row['credit']), (ORIGINAL, 'failed', 'released'))
        self.assertEqual(row['error_code'], 'provider_content_rejected')
        self.assertEqual(row['diagnostics']['latest']['causes'][0]['code'], POLICY['code'])
        self.assertNotIn(POLICY['message'], json.dumps(self.progress_rows(e)))
        self.assertNotIn(self.original(e).intent.prompt, json.dumps(row))

    @provider_evidence(calls=3, submits=1, polls=2)
    def test_unchanged_video_blocks_new_intent_but_queries_accepted_sibling(self):
        e = self.accepted()
        for target in ('other', 'duplicate'):
            with self.assertRaises(OperationError), tx() as cur:
                host.intent(cur, replace(e, target=target), authorize=lambda *_:e.route)
            self.assertEqual(self.step(e, dict(id=ORIGINAL, status='running')).attempt.state, 'accepted')
        self.assertEqual(self.read(e)['credit'], 'frozen')

    @provider_evidence(calls=4, submits=1, polls=1)
    def test_reconciliation_keeps_original_video_policy_refusal_and_request_key(self):
        e = self.accepted()
        with tx() as cur:
            e = takeover(cur, e)
        self.terminal(e)
        self.assertFalse(self.step(e).receipt.posted)
        self.assertEqual(self.read(e)['task_id'], ORIGINAL)

    @provider_evidence(calls=5, submits=2, polls=1, jobs=3)
    def test_same_video_model_aliases_cannot_repeat_policy_rejection(self):
        # No verified pre-acceptance video moderation envelope exists. A matched
        # terminal rejection is conclusive and must not enable a model alias.
        e = self.accepted()
        self.terminal(e)
        for model in ('alias-1', 'alias-2'):
            forged = replace(e.approved.quote, route=replace(e.route, model=model))
            with self.assertRaises(OperationError), tx() as cur:
                host.intent(cur, replace(e, approved=replace(e.approved, quote=forged)), authorize=lambda *_:e.route)

        plan = self.original(e)
        route = replace(plan.route, ref=replace(plan.route.ref, version='v2'))
        alias = replace(plan, revision=plan.revision+1, route=route)
        repeated = self.bind_inputs([alias], order_key='second')
        self.assertNotEqual(repeated.request, e.request)
        self.assertNotEqual(repeated.input_digest, e.input_digest)
        self.assertEqual(repeated.approved.quote.video_policy_key, e.approved.quote.video_policy_key)
        blocked = self.step(repeated)
        self.assertIsNone(blocked.attempt)
        self.assertEqual(blocked.receipt.reason, 'undeliverable')
        with tx() as cur:
            cur.execute("""SELECT state,amount_units,released_units FROM credit_order_items
                           WHERE owner_id=%s AND order_key='second' AND target=%s""", (e.owner_id, e.target))
            row = cur.fetchone()
            self.assertEqual((row['state'], row['released_units']), ('released', row['amount_units']))
            cur.execute("""EXPLAIN SELECT id FROM direct_execution_bindings FORCE INDEX(ix_direct_policy_refusal)
                           WHERE policy_refusal=%s LIMIT 1 FOR SHARE""", (e.approved.quote.video_policy_key,))
            self.assertEqual(cur.fetchone()['key'], 'ix_direct_policy_refusal')
        revised = replace(plan, revision=alias.revision+1, intent=replace(plan.intent, prompt='Different scene'))
        corrected = self.bind_inputs([revised], order_key='third')
        self.assertEqual(self.step(corrected, dict(id='corrected')).attempt.state, 'accepted')

    @provider_evidence(calls=4, submits=1, polls=2)
    def test_nested_policy_after_acceptance_uses_original_video_input(self):
        e = self.accepted()
        self.assertEqual(self.step(e, dict(id=ORIGINAL, status='running')).attempt.state, 'accepted')
        sent = self.sent[e.job_id, e.request][1]
        original = self.original(e)
        changed = replace(original, intent=replace(original.intent, prompt='Different scene'))
        self.assertNotEqual(changed.compile().quote, e.approved.quote)
        self.assertEqual(original.intent.prompt, sent['content'][0]['text'])
        self.assertEqual(original.route.upstream_id, sent['model'])
        with self.assertRaises(ValueError):
            direct_snapshot.decode_one(direct_snapshot.encode([changed]), target=e.target,
                                       expected_quote_digest=e.batch_digest)
        self.terminal(e)

    @provider_evidence(calls=3, submits=1, polls=1)
    def test_legacy_policy_recovery_uses_immutable_video_archive(self):
        # Retain the historical selector. The only supported archive now is
        # the approved direct snapshot, independent of the editable draft.
        e = self.accepted()
        self.plans.clear()
        with tx() as cur:
            e = takeover(cur, e)
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (e.job_id,))
            snapshot = db.decode(cur.fetchone()['payload'])['_direct_snapshot']
        plan, compiled = direct_snapshot.recover_one(snapshot, target=e.target, expected_quote_digest=e.batch_digest)
        self.assertEqual(compiled.quote, e.approved.quote)
        self.assertEqual(plan.intent.prompt, self.sent[e.job_id, e.request][1]['content'][0]['text'])
        self.terminal(e)

    @provider_evidence(calls=2, submits=1)
    def test_ambiguous_policy_metadata_never_releases_video_request(self):
        e = self.fixture()
        result = self.step(e, dict(error=POLICY), 503)
        self.assertEqual(result.attempt.state, 'unknown')
        self.assertEqual(result.attempt.incident.failure().side_effect_state, 'unknown')
        self.assertIsNone(self.step(e).receipt)
        row = self.read(e)
        self.assertEqual(row['error_code'], 'provider_submission_unknown')
        self.assertEqual((row['task_id'], row['state'], row['credit']), (None, 'unknown', 'frozen'))
        self.assertEqual(row['diagnostics']['latest']['causes'][0]['code'], POLICY['code'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
