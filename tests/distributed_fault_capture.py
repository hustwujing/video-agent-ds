"""Owned fault-node observations, independent of the final unittest verdict."""
from collections import Counter
import json
from pathlib import Path
import signal

from distributed_lab import Child
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, telemetry


ROUTES = {
    'database_partition_and_late_old_worker_finish': ('director', 'director_recover'),
    'deleted_origin_node_restores_material_via_http_store': ('material_write', 'material_read'),
    'http_acceptance_arrives_after_real_lease_takeover': ('provider_submit', 'provider_recover'),
    'kill_after_upstream_acceptance_does_not_submit_again': ('provider_submit', 'provider_recover'),
    'kill_during_transaction_rolls_back_task_and_counter': ('uncommitted', 'read_turn'),
    'killed_maintenance_owner_releases_database_barrier': ('maintenance', 'probe'),
    'killed_worker_recovers_without_replaying_unknown_turn': ('director', 'director_recover'),
    'lost_redis_notification_still_discovers_sql_task': ('waiter',),
    'offline_maintenance_blocks_node_with_independent_data_root': ('maintenance', 'probe'),
    'offline_maintenance_refuses_existing_remote_reader': ('reader', 'maintenance'),
    'partitioned_maintenance_cannot_resume_writes_after_losing_authority': ('maintenance_late_write',),
    'paused_maintenance_cannot_revive_an_expired_lease': ('maintenance_late_write', 'probe'),
    'provider_global_budget_8_baseline': ('provider_budget', 'provider_budget'),
    'provider_global_budget_30_and_release': ('provider_budget', 'provider_budget'),
}


class ObservedNode(Child):
    def __init__(self, script, environment, mode, *args):
        self.mode = mode
        self.database = environment['XIAOBAI_DB_NAME']
        self.root = Path(environment['XIAOBAI_DATA'])
        self.events = Counter()
        super().__init__(script, environment, mode, *args)

    def receive(self, event, timeout=20):
        result = super().receive(event, timeout)
        if result.get('pid', self.process.pid) != self.process.pid:
            raise AssertionError('Worker replied under a different process ID')
        self.events[event] += 1
        return result


def start(test, script, environment, mode, *args):
    def launch():
        node = ObservedNode(script, environment, mode, *args)
        test.children.append(node)
        return node

    return test.trace.call('distributed_lab.' + mode, launch,
                           lambda node: dict(result_category='worker_started', resource_count=int(node.process.pid > 0)))


def classify(record, selector, mode):
    event = record['event']
    if (selector == 'test_lost_redis_notification_still_discovers_sql_task'
            and record.get('error_type') == 'ConnectionError' and not record.get('error_code')):
        if (mode == 'waiter' and event == 'priority.cache_update_failed'
                and record.get('error_phase') == 'priority_publish' and record.get('suppressed') == 0):
            record.update(error_code='waiter_priority_publish_failed', injection_point=selector,
                          reason='redis_tcp_partition', failed_count=1)
        allowed = {'parent': ('publish_failed', 'event_publish_failed'),
                   'waiter': ('wait_failed', 'event_publish_failed')}
        if event in {'redis.turn_ready.' + op for op in allowed.get(mode, ())}:
            record.update(error_code=mode + '_' + event.split('.')[-1], error_phase='notification',
                          injection_point=selector, reason='redis_tcp_partition', failed_count=1)
    if (selector == 'test_kill_after_upstream_acceptance_does_not_submit_again'
            and mode == 'provider_recover' and event == 'job.result.prepared'
            and record.get('error_code') == 'direct_delivery_unavailable'
            and record.get('status') == 'failed' and record.get('error_phase') == 'delivery'):
        record['injection_point'] = selector
    if (selector == 'test_kill_after_upstream_acceptance_does_not_submit_again'
            and mode == 'provider_recover' and event == 'media.direct.finishing'
            and record.get('status') == 'failed'):
        record.update(error_code='direct_terminal_failed',error_phase='delivery',
                      injection_point=selector,reason='unconfirmed_hold_expired',failed_count=1)
    if (selector in ('test_provider_global_budget_8_baseline','test_provider_global_budget_30_and_release')
            and mode == 'provider_budget' and event == 'media.transport_failed'
            and record.get('transport_phase') == 'submission' and record.get('error_type') == 'TimeoutError'
            and any(site.get('file') == 'check_distributed_faults.py' and site.get('function') == 'send'
                    for fault in record.get('exception_chain',[]) for site in fault.get('sites',[]))):
        record.update(error_code='submission_receipt_timeout',error_phase='submission',
                      injection_point=selector,reason='lost_post_response',failed_count=1)


def run(test, method):
    selector = test._testMethodName
    expected = ROUTES[selector.removeprefix('test_')]
    with DirectToolEvidence(selector, {'execution_id': db.ident()}) as trace:
        test.trace = trace

        def annotate(log):
            record = json.loads(log.getMessage())
            if record.get('execution_id') == trace.identities['execution_id']:
                classify(record, selector, 'parent')
                log.msg, log.args = json.dumps(record, separators=(',', ':')), ()
            return True

        telemetry.log.addFilter(annotate)
        try:
            method()
        finally:
            telemetry.log.removeFilter(annotate)
        for node in test.children:
            node.close()
            test.assertFalse(node.thread.is_alive())
            test.assertLess(len(node.lines), 200)
            for line in node.lines:
                test.assertLess(len(line), 4000)
                if not line.strip():
                    continue
                record = json.loads(line)
                if 'test_event' in record:
                    if record['test_event'] == 'error':
                        test.assertEqual(selector, 'test_offline_maintenance_refuses_existing_remote_reader')
                        test.assertEqual(record['error_type'], 'RuntimeError')
                        test.assertEqual(record['message'], 'Other SQL clients remain connected; maintenance drain timed out')
                    if record['test_event'] == 'maintenance_exit':
                        test.assertEqual(node.mode, 'maintenance_late_write')
                        test.assertIn(record['error_type'], ('RuntimeError', 'OperationalError'))
                    continue
                test.assertIn('event', record)
                classify(record, selector, node.mode)
                record.update(case=selector, **trace.identities)
                raw = json.dumps(telemetry.scrub(record), separators=(',', ':')) + '\n'
                print(raw, end='', flush=True)
                trace.collector.feed('process_output', raw.encode())

        def routing():
            test.assertEqual(tuple(n.mode for n in test.children), expected)
            for node in test.children:
                test.assertTrue(node.events)
                test.assertEqual(node.process.args[2:4], ['--worker', node.mode])
            return dict(resource_count=len(test.children), result_count=sum(sum(n.events.values()) for n in test.children))

        def unique():
            keys = [request['key'] for request in test.http.requests]
            test.assertEqual(len(keys), test.http.posts)
            test.assertEqual(len(set(keys)), len(keys))
            for node in test.children:
                for event, count in node.events.items():
                    if event not in ('connected', 'budget_results'):
                        test.assertEqual(count, 1)
            return dict(submit_count=len(keys), result_count=test.http.polls)

        def identity():
            test.assertEqual(len({node.process.pid for node in test.children}), len(expected))
            test.assertEqual(len({node.root for node in test.children}), len(expected))
            for node in test.children:
                test.assertEqual(node.database, test.name)
                test.assertEqual(node.root.parent, test.root)
                if node.process.returncode == -signal.SIGKILL:
                    test.assertIn((expected[0], selector.removeprefix('test_')), {
                        ('maintenance', 'killed_maintenance_owner_releases_database_barrier'),
                        ('uncommitted', 'kill_during_transaction_rolls_back_task_and_counter'),
                        ('director', 'killed_worker_recovers_without_replaying_unknown_turn'),
                        ('provider_submit', 'kill_after_upstream_acceptance_does_not_submit_again'),
                        ('material_write', 'deleted_origin_node_restores_material_via_http_store')})
                    test.assertIs(node, test.children[0])
                else:
                    test.assertIn(node.process.returncode, (0, -signal.SIGTERM))
            return dict(matched_count=len(test.children))

        trace.assertion('dedicated_tools_first', routing)
        trace.assertion('no_duplicate_side_effects', unique)
        trace.assertion('original_identity_preserved', identity)
