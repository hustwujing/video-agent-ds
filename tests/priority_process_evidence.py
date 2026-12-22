"""Observe real priority decisions and fences in the owned SQL/Redis fixture."""
from contextlib import ExitStack
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, media, telemetry, turns

# Measured service boundary, invocation count, user turns in the original conversation.
ROUTES = {
    'test_cache_miss_and_unavailable_never_read_database': ('classification', 2, 0),
    'test_user_grade_update_refresh_demotion_and_version_guard': ('classification', 3, 0),
    'test_priority_behind_normal_promotes_conversation_without_reordering': ('claim', 3, 2),
    'test_cancelling_priority_tail_restores_normal_projection': ('cancel', 1, 2),
    'test_duplicate_message_does_not_upgrade_or_double_count': ('enqueue', 2, 1),
    'test_preferred_lane_and_empty_lane_fallback': ('claim', 4, 2),
    'test_skip_locked_does_not_reset_ready_counts': ('claim', 2, 1),
    'test_running_video_survives_director_round_completion': ('media_claim', 2, 2),
    'test_fast_cleanup_retries_renew_only_their_own_flag': ('cleanup', 2, 1),
    'test_two_flags_end_in_reverse_order_and_old_updates_cannot_resurrect': ('classification', 4, 0),
    'test_fenced_heartbeat_renews_its_flag_without_message_reads_renewing': ('classification', 7, 2),
    'test_expired_flag_is_normal_without_sql_or_cache_repopulation': ('classification', 1, 0),
    'test_transaction_rollback_does_not_activate_or_publish_priority': ('classification', 1, 0),
    'test_missing_worker_flag_expires_but_does_not_release_sql_quota': ('classification', 1, 1),
    'test_cache_update_failure_does_not_rollback_committed_task_or_counts': ('claim', 1, 1),
    'test_http_only_cached_hints_classify_and_client_cannot_elevate': ('post', 4, 2),
    'test_additive_migration_preserves_original_rows_and_is_idempotent': ('apply', 2, 1),
    'test_sigkill_recovery_preserves_counts_and_old_lease_is_fenced': ('claim', 2, 2),
    'test_independent_processes_respect_one_global_slot': ('child_claim', 3, 1),
    'test_active_user_grade_survives_all_task_flags_removal': ('classification', 1, 0),
}


def boundary(case, action):
    if action == 'post':
        from fastapi.testclient import TestClient
        return TestClient, 'post', 'api.message_or_studio_action'
    if action == 'apply':
        from scripts import migrate_priority_dispatch
        return migrate_priority_dispatch, 'apply', 'priority.migrate'
    if action == 'cleanup':
        import sys
        from shared.settings import BUSINESS, ROOT
        with patch.object(sys, 'path', [str(ROOT/'edit-worker'), str(BUSINESS), *sys.path]):
            import aliyun
        return aliyun, 'cleanup', 'sandbox.cleanup'
    if action == 'media_claim':
        return media, 'claim', 'media.claim'
    if action in ('claim', 'cancel'):
        return turns, action, 'turns.' + action
    return case, action, 'priority.' + action


def observe(case, method):
    selector = case._testMethodName
    action, expected, user_turns = ROUTES[selector]
    target, attribute, operation = boundary(case, action)
    original = getattr(target, attribute)
    outcomes = []
    with DirectToolEvidence(selector, {'conversation_id':case.cid}) as evidence:
        def summarize(result):
            if action == 'classification':
                category = 'priority' if result[0] else 'normal'
            elif action == 'post':
                category = 'http_' + str(result.status_code)
            elif action in ('claim', 'child_claim', 'media_claim'):
                value = result[1] if action == 'child_claim' else result
                category = 'claimed' if value else 'empty'
            else:
                category = 'returned'
            outcomes.append(category)
            return {'result_category':category, 'result_count':int(category!='empty')}

        def observed(*args, **kwargs):
            return evidence.call(operation, lambda:original(*args, **kwargs), summarize,
                                 injection_point=selector)

        with ExitStack() as stack:
            stack.enter_context(patch.object(target, attribute, observed))
            if selector in {'test_cache_miss_and_unavailable_never_read_database',
                             'test_cache_update_failure_does_not_rollback_committed_task_or_counts'}:
                from shared import error_diagnostics
                report = error_diagnostics.report
                phase = 'priority_read' if action == 'classification' else 'priority_publish'
                def cache_error(name, **fields):
                    if fields.get('error_phase') == phase and fields.get('error_type') == 'RedisError':
                        fields.update(error_code='redis_unavailable', reason='injected_redis_outage',
                                      injection_point=selector, failed_count=1)
                    report(name, **fields)
                stack.enter_context(patch.object(error_diagnostics, 'report', cache_error))
            if action == 'cleanup':
                event = telemetry.event
                def cleanup_event(name, **fields):
                    if name == 'sandbox.cleanup_retry' and fields.get('error_type') == 'OSError':
                        fields.update(error_code='cleanup_io_error', error_phase='cleanup', result_count=len(outcomes))
                    event(name, **fields)
                stack.enter_context(patch.object(telemetry, 'event', cleanup_event))
            method()

        def route():
            case.assertEqual([row['name'] for row in evidence.calls], [operation]*expected)
            case.assertEqual(len(outcomes), expected)
            if action == 'child_claim':
                case.assertEqual(outcomes.count('claimed'), 1)
            if action == 'media_claim':
                case.assertEqual(outcomes, ['claimed', 'claimed'])
            return {'matched_count':len(outcomes)}

        def identity():
            with db.tx() as cur:
                cur.execute('SELECT owner_id FROM conversations WHERE id=%s AND is_deleted=0', (case.cid,))
                case.assertEqual(cur.fetchone()['owner_id'], case.uid)
            case.assertTrue(all(row['conversation_id']==case.cid for row in evidence.calls))
            return {'matched_count':len(evidence.calls)}

        def duplicate():
            # Outside cache-only read guards. Do not change the operation under test.
            with db.tx() as cur:
                cur.execute("SELECT id,dedupe_key FROM turns WHERE conversation_id=%s AND source='user' "
                            "AND is_deleted=0 LIMIT 4", (case.cid,))
                rows = cur.fetchall()
            case.assertEqual(len(rows), user_turns)
            case.assertEqual(len({row['dedupe_key'] for row in rows}), user_turns)
            case.assertEqual(len({row['call_id'] for row in evidence.calls}), expected)
            return {'result_count':len(rows)}

        evidence.assertion('dedicated_tools_first', route)
        evidence.assertion('original_identity_preserved', identity)
        evidence.assertion('no_duplicate_side_effects', duplicate)
