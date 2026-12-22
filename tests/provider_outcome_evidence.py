"""Observe the paid host, real disposable SQL and controlled provider HTTP replies."""
import asyncio
from dataclasses import replace
from functools import wraps
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'edit-worker')]
from check_direct_batch import BatchSqlChecks, plans
from check_direct_execution import isolated_schema, tx
from direct_generation import advance
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, direct_execution, direct_snapshot, telemetry
from shared.direct_local import run_sql
from shared.direct_media_http import Response
from shared.media_reconciliation import direct_reader
from shared.media_routes import RouteAccess, RouteChoice, RouteRegistry
from shared.objects import ObjectStore
from test_direct_media_adapters import adapter, intents


DIRECT_EXPECTED_ERRORS = {
    'test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt': [
        {'code': 'provider_rate_limited', 'phase': 'submission', 'injection_point': 'test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}}],
    'test_known_rejections_apply_to_images_and_videos_without_message_matching': [
        {'code': 'provider_invalid_arguments', 'phase': 'submission', 'injection_point': 'test_known_rejections_apply_to_images_and_videos_without_message_matching', 'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}}],
    'test_late_reconciliation_cannot_reopen_definitively_rejected_request': [
        {'code': 'provider_invalid_arguments', 'phase': 'submission', 'injection_point': 'test_late_reconciliation_cannot_reopen_definitively_rejected_request', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_late_rejection_settles_only_original_request_after_parent_lease_loss': [
        {'code': 'provider_invalid_arguments', 'phase': 'submission', 'injection_point': 'test_late_rejection_settles_only_original_request_after_parent_lease_loss', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_new_codes_http_status_and_rejection_text_alone_remain_unknown': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_new_codes_http_status_and_rejection_text_alone_remain_unknown', 'min_count': 5, 'max_count': 5, 'expected_data': {'result_count': 0}}],
    'test_original_task_receipt_wins_over_rejection_metadata': [
        {'code': 'provider_task_pending', 'phase': 'status', 'injection_point': 'test_original_task_receipt_wins_over_rejection_metadata', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_refusal_after_forced_release_keeps_release_state_and_adds_original_evidence': [
        {'code': 'provider_rate_limited', 'phase': 'submission', 'injection_point': 'test_refusal_after_forced_release_keeps_release_state_and_adds_original_evidence', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_partial_rejection_visible_while_original_request_still_running': [
        {'code': 'provider_invalid_arguments', 'phase': 'submission', 'injection_point': 'test_partial_rejection_visible_while_original_request_still_running', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_generation_counts_follow_target_outcomes_and_rollback': [],
    'test_progress_receipts_have_indexed_hard_bound': [
        {'code': 'invalid_input', 'phase': 'input_validation', 'injection_point': 'test_progress_receipts_have_indexed_hard_bound', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_untrusted_conflicting_acceptance_never_polls_or_replays': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_untrusted_conflicting_acceptance_never_polls_or_replays', 'min_count': 3, 'max_count': 3, 'expected_data': {'result_count': 0}}],
    'test_ambiguous_policy_metadata_never_releases_video_request': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_ambiguous_policy_metadata_never_releases_video_request', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_legacy_policy_recovery_uses_immutable_video_archive': [
        {'code': 'provider_content_rejected', 'phase': 'execution', 'injection_point': 'test_legacy_policy_recovery_uses_immutable_video_archive', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_nested_policy_after_acceptance_uses_original_video_input': [
        {'code': 'provider_content_rejected', 'phase': 'execution', 'injection_point': 'test_nested_policy_after_acceptance_uses_original_video_input', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_same_video_model_aliases_cannot_repeat_policy_rejection': [
        {'code': 'provider_content_rejected', 'phase': 'execution', 'injection_point': 'test_same_video_model_aliases_cannot_repeat_policy_rejection', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_reconciliation_keeps_original_video_policy_refusal_and_request_key': [
        {'code': 'provider_content_rejected', 'phase': 'execution', 'injection_point': 'test_reconciliation_keeps_original_video_policy_refusal_and_request_key', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_unchanged_video_blocks_new_intent_but_queries_accepted_sibling': [],
}


def validation_error(error):
    if not isinstance(error, ValueError):
        raise error
    return dict(error_code='invalid_input', error_phase='input_validation', side_effect_state='none',
                reason='owned_invalid_input', data=dict(result_count=0))


class DirectOutcomes(unittest.TestCase):
    """No live credential, object access or provider fallback in these fixtures."""

    def setUp(self):
        self.enterContext(isolated_schema())
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET='', XIAOBAI_REDIS_URL='',
                                     XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE='50',
                                     XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='20'))
        self.root = Path(self.enterContext(TemporaryDirectory(dir=ROOT / '.data')))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.jobs, self.sent, self.queried = {}, {}, []
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())

    def fixture(self, name='ark-video', *, pair=False):
        route = adapter(name).route
        sample = next(intent for intent in intents(name) if not intent.reference_png)
        inputs = [replace(plan, route=route, intent=sample) for plan in plans()[:2 if pair else 1]]
        return self.bind_inputs(inputs)

    def bind_inputs(self, inputs, *, order_key='order'):
        route = inputs[0].route
        BatchSqlChecks.bind(self, inputs, order_key=order_key)
        self.assertNotIn(self.a.job_id, self.jobs)
        self.jobs[self.a.job_id] = self.a
        self.choice = RouteChoice(role=route.adapter.role, selection_revision=inputs[0].selection_revision, explicit=route.ref)
        self.registry = RouteRegistry(adapters=(route.adapter,), routes=(route,), limit=1,
                                      access=(RouteAccess(route, 'probe', True, True, True),),
                                      reconcilers=(direct_reader(route),))
        with tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s FOR UPDATE', (self.a.job_id,))
            data = db.decode(cur.fetchone()['payload'])
            data['_direct_snapshot'] = direct_snapshot.encode(inputs)
            cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s', (db.encode(data), self.a.job_id))
        return self.a

    def snapshot(self, e):
        with tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (e.job_id,))
            return db.decode(cur.fetchone()['payload'])['_direct_snapshot']

    def original(self, e):
        return direct_snapshot.decode_one(self.snapshot(e), expected_quote_digest=e.batch_digest, target=e.target,
                                          reference=getattr(self, 'reference', None))

    def read(self, e):
        with tx() as cur:
            cur.execute("""SELECT p.state,p.error_code,p.receipt,p.task_id,b.diagnostics,b.binding,b.result_ref,i.state AS credit
                           FROM provider_attempts p JOIN direct_execution_bindings b ON b.attempt_id=p.pk_id
                           JOIN credit_order_items i ON i.id=b.credit_item_id
                           WHERE p.job_id=%s AND p.request_key=%s""", (e.job_id, e.request))
            row = cur.fetchone()
        self.assertIsNotNone(row)
        for field in ('receipt', 'diagnostics', 'binding'):
            row[field] = db.decode(row[field]) or {}
        self.assertEqual(row['binding'], db.decode(db.encode(e.binding())))
        return row

    def call(self, name, e, invoke, *, phase='submission', failure=None):
        with telemetry.bind(job_id=e.job_id, conversation_id=e.conversation_id, turn_id=e.owner_id,
                            request_key=e.request, error_phase=phase, result_count=0, reason='controlled_provider_response'):
            return self.trace.call(name, invoke, lambda result:dict(
                result_category=name + '_returned', result_count=int(bool(result))),
                injection_point=self._testMethodName, failure=failure)

    def transport(self, e, body, status, during=None):
        original = self.original(e)
        case = self

        class Controlled:
            async def send(self, route, request):
                case.assertEqual(route, e.route)
                case.assertIsNotNone(body, 'Unexpected external operation')
                row = await run_sql(case.read, e)  # independent read before every response
                case.assertEqual(row['credit'], 'frozen')
                ref = (e.job_id, e.request)
                if request.method == 'POST':
                    case.assertEqual(row['state'], 'submitting')
                    case.assertNotIn(ref, case.sent)
                    case.assertEqual(request, adapter(route.ref.route_id).prepare(original.compile().intent))
                    case.sent[ref] = (e, json.loads(request.body))
                else:
                    case.assertEqual(request.method, 'GET')
                    if row['state'] == 'completed':
                        case.assertIsNone(row['result_ref'])
                        case.assertEqual(row['diagnostics']['collection']['first']['collection_operation'], 'receipt_archive')
                    else:
                        case.assertEqual(row['state'], 'accepted')
                    case.assertEqual(request.path, '/contents/generations/tasks/' + row['task_id'])
                    case.assertIsNone(request.body)
                    case.queried.append((ref, row['task_id']))
                if during:
                    await run_sql(during)
                return Response(status, json.dumps(body).encode())

        return Controlled()

    def step(self, e, body=None, status=200, *, phase='submission', during=None):
        original = self.original(e)

        def finalize(cur, execution, receipt, ref):
            self.assertIsNone(ref)
            self.assertFalse(receipt.can_publish)

        return self.call('direct_generation.advance', e, lambda:asyncio.run(advance(
            e, original, authority=lambda cur, current:(self.choice, original.compile().quote),
            registry=self.registry, transport=self.transport(e, body, status, during), store=self.store, root=self.root,
            deadline=monotonic()+15, allowed_hosts=(), transaction=tx, finalize=finalize)), phase=phase)

    def progress_rows(self, e):
        with tx() as cur:
            cur.execute("""SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_id=%s
                           AND is_deleted=0 AND kind='job.progress' ORDER BY seq LIMIT 30""",
                        (e.conversation_id, e.job_id))
            return [db.decode(row['payload']) for row in cur.fetchall()]


def provider_evidence(*, calls, submits=0, polls=0, jobs=1, rows=None, operations=None):
    """Match actual requests to their original approval, immutable inputs and committed SQL."""
    def decorate(method):
        @wraps(method)
        def run(case):
            with DirectToolEvidence(case._testMethodName, {'execution_id':db.ident()}) as trace:
                case.trace = trace
                method(case)
                records = {}
                with tx() as cur:
                    for jid, e in case.jobs.items():
                        cur.execute('SELECT conversation_id,turn_id,owner_id FROM media_jobs WHERE id=%s', (jid,))
                        case.assertEqual(cur.fetchone(), dict(conversation_id=e.conversation_id,
                                                             turn_id=e.owner_id, owner_id=e.owner_id))
                        cur.execute('SELECT request_key,conversation_id,media_kind,item_id,task_id FROM provider_attempts '
                                    'WHERE job_id=%s ORDER BY request_key LIMIT 302', (jid,))
                        for row in cur.fetchall():
                            case.assertEqual(row['conversation_id'], e.conversation_id)
                            ref = jid, row['request_key']
                            case.assertNotIn(ref, records)
                            records[ref] = row

                def routing():
                    expected = operations or ['direct_generation.advance'] * calls
                    case.assertEqual([c['name'] for c in trace.calls], expected)
                    case.assertEqual(len(trace.calls), calls)
                    case.assertEqual(len(case.queried), polls)
                    return dict(result_count=len(trace.calls), expected_count=calls)

                def duplicates():
                    case.assertEqual(len(case.sent), submits)
                    case.assertEqual(len(records), submits if rows is None else rows)
                    if rows is None:
                        case.assertEqual(set(records), set(case.sent))
                    return dict(submit_count=len(case.sent), resource_count=len(records))

                def identities():
                    case.assertEqual(len(case.jobs), jobs)
                    for ref, (e, _) in case.sent.items():
                        row = records[ref]
                        case.assertEqual(ref, (e.job_id, direct_execution.request_key(e.job_id, e.target)))
                        case.assertEqual((row['media_kind'], row['item_id']), (e.route.adapter.role, e.target))
                        case.assertEqual(case.original(e).compile().quote, e.approved.quote)
                        case.read(e)
                    for ref, task in case.queried:
                        case.assertEqual(records[ref]['task_id'], task)
                    return dict(matched_count=len(case.jobs), expected_count=jobs)

                trace.assertion('dedicated_tools_first', routing)
                trace.assertion('no_duplicate_side_effects', duplicates)
                trace.assertion('original_identity_preserved', identities)
        return run
    return decorate


BATCH_EXPECTED_ERRORS = {
    'test_approved_batch_starts_all_items_once_with_bounded_concurrency': [],
    'test_cancel_snapshot_uses_indexed_bounded_queries_and_is_reused': [],
    'test_cancelled_image_dag_still_reconciles_previously_accepted_children': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_cancelled_image_dag_still_reconciles_previously_accepted_children', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_cancelled_image_dependency_stays_closed_after_lease_takeover': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_cancelled_image_dependency_stays_closed_after_lease_takeover', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_cancelled_image_job_reconciles_all_accepted_siblings': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_cancelled_image_job_reconciles_all_accepted_siblings', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_cancelled_image_takeover_recovers_originals_without_local_references': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_cancelled_image_takeover_recovers_originals_without_local_references', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_cancelled_job_still_reconciles_every_accepted_shot': [],
    'test_cancelled_video_takeover_recovers_originals_without_local_references': [],
    'test_collection_retry_keeps_all_original_receipts_without_new_submissions': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_collection_retry_keeps_all_original_receipts_without_new_submissions', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_fatal_original_image_still_drains_accepted_siblings_outside_current_wave': [
        {'code': 'provider_invalid_arguments', 'phase': 'submission', 'injection_point': 'test_fatal_original_image_still_drains_accepted_siblings_outside_current_wave', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_fatal_original_video_still_drains_accepted_siblings_outside_current_wave': [
        {'code': 'provider_unclassified_error', 'phase': 'execution', 'injection_point': 'test_fatal_original_video_still_drains_accepted_siblings_outside_current_wave', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_full_provider_budget_never_switches_video_or_image_route': [],
    'test_image_collection_retries_original_receipts_without_resubmission': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_image_collection_retries_original_receipts_without_resubmission', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_image_dependency_late_completion_cannot_reopen_cancelled_dag': [
        {'code': 'direct_plan_missing', 'phase': 'submission', 'injection_point': 'test_image_dependency_late_completion_cannot_reopen_cancelled_dag', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_independent_images_submit_once_with_bounded_parallelism': [],
    'test_original_recovery_cannot_create_a_missing_attempt': [
        {'code': 'direct_identity_conflict', 'phase': 'reconciliation', 'injection_point': 'test_original_recovery_cannot_create_a_missing_attempt', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_pending_images_do_not_starve_siblings_after_takeover': [],
    'test_pending_receipts_do_not_starve_later_shots_after_takeover': [],
    'test_state_capacity_drains_original_without_cancellation_or_new_sibling': [],
    'test_unknown_image_submission_never_switches_route_or_resubmits': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_unknown_image_submission_never_switches_route_or_resubmits', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_unknown_video_submission_never_switches_route_or_resubmits': [
        {'code': 'provider_submission_unknown', 'phase': 'submission', 'injection_point': 'test_unknown_video_submission_never_switches_route_or_resubmits', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
}


CONTINUATION_EXPECTED_ERRORS = {
    'test_chain_uses_original_task_takes_and_replay_never_resubmits': [],
    'test_full_size_tail_keeps_exact_file_binding_and_replay_never_resubmits': [],
    'test_full_size_tail_recovery_keeps_original_source_receipt': [],
    'test_full_size_tail_cancel_before_dependent_submit_prevents_upload': [],
    'test_pending_source_blocks_dependents_but_independent_shot_completes': [],
    'test_recovery_uses_original_receipt_even_when_source_take_unavailable': [],
    'test_cancel_after_source_completion_stops_dependent_submission_and_upload': [],
    'test_cancel_while_source_running_late_completion_never_schedules_dependent': [],
    'test_cancelled_continuation_stays_closed_after_lease_takeover': [],
}
