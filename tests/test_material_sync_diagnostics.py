"""Retain actual failure causes at INFO without exposing them in public status."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from shared import failure_diagnostics as sink, material_search, material_sync, sync_diagnostics


@contextmanager
def unlocked(**kwargs):
    yield True


class MaterialSyncDiagnostics(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.data/tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.enterContext(patch.object(sink, 'DATA', self.root))

    def records(self):
        return [json.loads(line) for line in (self.root / 'diagnostics/material-sync-failures.jsonl').read_text().splitlines()]

    def failure(self):
        try:
            raise TimeoutError("Milvus deadline exceeded token='private token' password=privatepass https://u:p@host/query?key=private")
        except TimeoutError as cause:
            try:
                raise sync_diagnostics.SyncFailure('material_search_unavailable', 'search_health', '检索不可用') from cause
            except sync_diagnostics.SyncFailure as error:
                return error

    def test_info_evidence_retains_chain_sites_and_redacts_secrets(self):
        info = sync_diagnostics.record(self.failure(), phase='sync_lock', node='owned', service='api')
        self.assertTrue(info['evidence_saved'])
        self.assertEqual(info['phase'], 'search_health')
        row = self.records()[0]
        self.assertEqual(row['trace_id'], info['trace_id'])
        self.assertEqual([r['type'] for r in row['exceptions']], ['SyncFailure', 'TimeoutError'])
        self.assertIn('Milvus deadline exceeded', row['exceptions'][1]['message'])
        self.assertTrue(row['exceptions'][1]['frames'])
        encoded = json.dumps(row)
        for secret in ('private token', 'privatepass', 'u:p@', '?key=private'):
            self.assertNotIn(secret, encoded)
        self.assertNotIn('message', info)
        self.assertEqual(os.stat(self.root / 'diagnostics/material-sync-failures.jsonl').st_mode & 0o777, 0o600)

    def test_search_health_can_preserve_original_exception_without_changing_boolean_callers(self):
        class Client:
            def get_server_version(self, **kwargs):raise TimeoutError('rpc deadline')
        with patch.object(material_search, 'client', return_value=Client()), patch.object(material_search, 'reset_client') as reset:
            self.assertFalse(material_search.health())
            with self.assertRaisesRegex(TimeoutError, 'rpc deadline'): material_search.health(raise_errors=True)
            self.assertEqual(reset.call_count, 2)

    def test_sync_captures_health_cause_and_index_lag_revisions(self):
        state = {'ready':True, 'applied_revision':8, 'current_revision':9, 'active_collection':'owned'}
        with patch.object(material_sync, 'sync_lock', unlocked), patch.object(material_search, 'ready_state', return_value=state), \
             patch.object(material_search, 'health', side_effect=TimeoutError('original rpc cause')):
            with self.assertRaises(sync_diagnostics.SyncFailure) as raised: material_sync.sync_once()
            self.assertIsInstance(raised.exception.__cause__, TimeoutError)
            self.assertEqual(raised.exception.phase, 'search_health')
            state['ready'] = False
            with self.assertRaises(sync_diagnostics.SyncFailure) as raised: material_sync.sync_once()
            info = sync_diagnostics.record(raised.exception, phase='sync_lock', node='owned', service='api')
            self.assertEqual(info['current_revision'], 9)
            self.assertEqual(info['applied_revision'], 8)

    def test_cleanup_and_status_report_failures_are_distinct_and_recovery_references_failure(self):
        sync = material_sync.Synchronizer(); sync.next_cleanup = float('inf')
        events = []; turns = 0
        def wait(_):
            nonlocal turns
            turns += 1
            if turns == 2:sync.stop.set()
        def report(state, *args, **kwargs):
            if state == 'error':raise OSError('status write failed')
        with patch.object(material_sync, 'sync_once', return_value={'revision':8,'collection':'owned'}), \
             patch.object(material_sync, 'collect_abandoned', side_effect=[RuntimeError('cache lock broken'), None]), \
             patch.object(sync, 'report', side_effect=report), patch.object(sync.stop, 'wait', side_effect=wait), \
             patch.object(material_sync.obs, 'event', side_effect=lambda name, **fields: events.append((name, fields))):
            sync.run()
        failed = next(fields for name, fields in events if name == 'library.sync.failed')
        self.assertEqual(failed['phase'], 'abandoned_cache_cleanup')
        report = next(fields for name, fields in events if name == 'library.sync.report_failed')
        self.assertEqual(report['phase'], 'error_status_report')
        recovered = next(fields for name, fields in events if name == 'library.sync.recovered')
        self.assertEqual(recovered['trace_id'], failed['trace_id'])
        self.assertEqual(len(self.records()), 2)

    def test_index_catchup_is_pending_but_explicit_faults_remain_failures(self):
        state={'ready':False,'state':'building','applied_revision':8,
               'current_revision':9,'active_collection':'owned','error':None}
        with patch.object(material_sync,'sync_lock',unlocked), \
             patch.object(material_search,'ready_state',return_value=state), \
             patch.object(material_search,'health') as health:
            for phase in ('building','ready'):
                state['state']=phase
                self.assertEqual(material_sync.sync_once(),{'pending':True,'revision':8,'target_revision':9})
            health.assert_not_called()
            state['error']='index build failed'
            with self.assertRaises(sync_diagnostics.SyncFailure):material_sync.sync_once()
            state.update(state='error',error=None)
            with self.assertRaises(sync_diagnostics.SyncFailure):material_sync.sync_once()
            state.update(state='ready',active_collection=None)
            with self.assertRaises(sync_diagnostics.SyncFailure):material_sync.sync_once()

    def test_pending_does_not_fake_startup_readiness_or_hide_prior_failure(self):
        sync=material_sync.Synchronizer();sync.next_cleanup=float('inf')
        reports=[];events=[];readiness=[]
        def wait(_):
            readiness.append(sync.ready.is_set())
            if len(readiness)==3:sync.stop.set()
        with patch.object(material_sync,'sync_once',side_effect=[TimeoutError('owned timeout'),
                {'pending':True,'revision':8,'target_revision':9},{'revision':9,'collection':'owned'}]), \
             patch.object(material_sync,'collect_abandoned'), \
             patch.object(sync,'report',side_effect=lambda state,*a,**kw:reports.append(state)), \
             patch.object(sync.stop,'wait',side_effect=wait), \
             patch.object(material_sync.obs,'event',side_effect=lambda name,**kw:events.append((name,kw))):
            sync.run()
        self.assertEqual(readiness,[False,False,True])
        self.assertEqual(reports,['error','pending','ready'])
        self.assertEqual([name for name,_ in events],['library.sync.failed','library.sync.pending',
                                                    'library.sync.ready','library.sync.recovered'])
        self.assertEqual(events[0][1]['trace_id'],events[-1][1]['trace_id'])
        self.assertEqual(len(self.records()),1)
        self.assertIsNone(sync.failure)

    def test_disk_failure_is_reported_without_losing_original_error(self):
        with patch.object(sink, '_append', side_effect=OSError('disk full')):
            info = sync_diagnostics.record(self.failure(), phase='sync_lock', node='owned', service='api')
        self.assertFalse(info['evidence_saved'])
        self.assertEqual(info['error_type'], 'SyncFailure')
        self.assertEqual(info['evidence_error_type'], 'OSError')

    def test_records_and_rotation_are_bounded(self):
        with patch.object(sink, 'MAX_BYTES', 4096):
            for _ in range(8):
                info = sync_diagnostics.record(RuntimeError('x' * 100000), phase='cache_cleanup', node='owned', service='api')
                self.assertTrue(info['evidence_saved'])
        files = list((self.root / 'diagnostics').glob('material-sync-failures.jsonl*'))
        self.assertEqual(len(files), 4)  # current, two backups, lock
        for path in files:
            self.assertLessEqual(path.stat().st_size, 4096)
            for line in path.read_bytes().splitlines(): self.assertLessEqual(len(line), sink.MAX_RECORD_BYTES)

    def test_real_milvus_sdk_connection_failure_retains_original_rpc_evidence(self):
        from pymilvus import MilvusClient
        # Own listener never speaks gRPC; no production service is disrupted.
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0)); listener.listen(1)
        uri = 'http://127.0.0.1:' + str(listener.getsockname()[1])
        state = {'ready':True, 'applied_revision':8, 'current_revision':8, 'active_collection':'owned'}
        from scripts.real_machine_hooks import DirectToolEvidence
        import hashlib
        import uuid

        selector = self._testMethodName
        execution_id = uuid.uuid4().hex
        with DirectToolEvidence(selector, {'execution_id': execution_id}) as trace, \
             patch.object(material_sync, 'sync_lock', unlocked), \
             patch.object(material_search, 'ready_state', return_value=state), \
             patch.object(material_search, 'client', side_effect=lambda: MilvusClient(uri=uri, timeout=0.2)) as client:
            def capture():
                with self.assertRaises(sync_diagnostics.SyncFailure) as raised:
                    material_sync.sync_once()
                return sync_diagnostics.record(raised.exception, phase='sync_lock', node='owned', service='api')

            info = trace.call('material_sync.sync_once', capture, lambda value: {
                'result_category': 'diagnostic_record', 'result_count': int(value['evidence_saved']),
                'failure': {'error_code': value['error_code'], 'error_phase': value['phase'],
                            'reason': 'owned_milvus_connection_failure', 'side_effect_state': 'none'}},
                injection_point=selector)
            self.assertTrue(info['evidence_saved'])

            def route():
                listener.settimeout(1)
                connection, peer = listener.accept()
                with connection:
                    self.assertEqual(peer[0], '127.0.0.1')
                    self.assertEqual(connection.getsockname(), listener.getsockname())
                return {'resource_count': client.call_count}

            def unique():
                client.assert_called_once()
                self.assertEqual(len(self.records()), 1)
                return {'result_count': len(self.records())}

            def identity():
                row, = self.records()
                self.assertEqual(row['trace_id'], info['trace_id'])
                path = self.root / 'diagnostics/material-sync-failures.jsonl'
                self.assertLessEqual(path.stat().st_size, sink.MAX_RECORD_BYTES)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), info['evidence_sha256'])
                chain = row['exceptions']
                self.assertEqual(chain[0]['type'], 'SyncFailure')
                self.assertIn('Milvus', chain[1]['type'])
                self.assertTrue(chain[1]['message'])
                self.assertTrue(chain[1]['frames'])
                return {'matched_count': len(chain), 'actual_bytes': path.stat().st_size}

            trace.assertion('dedicated_tools_first', route)
            trace.assertion('no_duplicate_side_effects', unique)
            trace.assertion('original_identity_preserved', identity)


if __name__ == '__main__': unittest.main(verbosity=2)
