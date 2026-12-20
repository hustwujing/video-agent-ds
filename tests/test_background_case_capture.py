from pathlib import Path
from types import SimpleNamespace
import unittest

from background_case_capture import BackgroundProfile, HTTP, RESTORES, install


class BackgroundObservation(unittest.TestCase):
    def profile(self):
        proof = BackgroundProfile(self.profile)
        proof.database = b'xiaobai_claim_check_expand_test'
        proof.methods = proof.assertions = proof.statements = 1
        return proof

    def test_injected_event_preserves_original_and_requires_exact_identity(self):
        import hashlib
        import json
        import logging
        from background_case_capture import FaultObserver
        from background_faults import PACK
        scope = dict(case='test_pack', execution_id='original')
        def event(**values):
            fields = dict(event='material.export.stage', job_id='job', call_id='lease', phase='pack', outcome='failed')
            fields.update(values)
            return logging.LogRecord('test',20,'',0,json.dumps(fields),(),None)
        for changes in (dict(outcome='committed'),dict(phase='transfer'),dict(job_id=''),
                        dict(error_type='RuntimeError'),dict(error_code='other'),dict(execution_id='foreign')):
            observer = FaultObserver(scope, [PACK])
            item = event(**changes)
            before = item.msg
            observer.filter(item)
            self.assertEqual(item.msg, before)
            self.assertFalse(observer.complete())
            with self.assertRaises(AssertionError):
                observer.errors('recovery')
        item = event()
        raw = item.msg
        observer = FaultObserver(scope, [PACK])
        observer.filter(event(outcome='started',job_id='other'))
        observer.filter(item)
        self.assertFalse(observer.complete())
        observer = FaultObserver(scope, [PACK])
        observer.filter(event(outcome='started'))
        observer.filter(item)
        self.assertTrue(observer.complete())
        verified = json.loads(item.msg)
        for k,v in json.loads(raw).items():
            self.assertEqual(verified[k],v)
        self.assertEqual(verified['original_record_sha256'],hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(observer.errors('recovery')[0]['observation_refs'],
                         [hashlib.sha256((item.msg+'\n').encode()).hexdigest()])

    def test_only_declared_nulls_can_be_filled_for_independent_model_requests(self):
        import json
        import logging
        from background_case_capture import FaultObserver
        from background_faults import DIRECTOR_REJECTION
        scope = dict(case='test_reject', run_id='unique')
        def record(request):
            fields = dict(event='director.model_result',model_request_id=request,turn_id='t',**DIRECTOR_REJECTION[3])
            return logging.LogRecord('test',20,'',0,json.dumps(fields),(),None)
        for second in ('one','two'):
            observer = FaultObserver(scope,[DIRECTOR_REJECTION]*2)
            first = record('one')
            observer.filter(first)
            self.assertEqual(json.loads(first.msg)['original_null_fields'],['error_code','error_phase','reason'])
            observer.filter(record(second))
            self.assertEqual(observer.complete(),second == 'two')

    def test_cluster_commands_and_local_ownership(self):
        from background_case_capture import native_child
        ports = []
        for n in ('20004','20005','20006'):
            args = ['/usr/bin/redis-server','--bind','127.0.0.1','--port',n,
                    '--cluster-enabled','yes','--cluster-config-file','nodes.conf','--dir',
                    '/tmp/native-redis-cluster-unit/' + n, '--save','','--appendonly','no',
                    '--maxmemory','8mb','--maxmemory-policy','allkeys-lru']
            self.assertEqual(native_child(args,ports),'redis')
            self.assertIsNone(native_child(args,ports))
        create = ['/usr/bin/redis-cli','--cluster','create', *['127.0.0.1:'+p for p in ports],
                  '--cluster-replicas','0','--cluster-yes']
        self.assertEqual(native_child(create,ports),'cluster')
        create[3] = '127.0.0.1:35000'
        self.assertIsNone(native_child(create,ports))

    def test_no_tools_foreign_queries_or_unclassified_processes(self):
        self.assertTrue(self.profile().complete())
        for field in ('external', 'foreign', 'active', 'tools'):
            proof = self.profile()
            setattr(proof, field, 1)
            self.assertFalse(proof.complete())
        with self.assertRaises(ValueError):
            install(BackgroundObservation)

    def test_approved_child_must_exit_and_match_actual_worker(self):
        proof = self.profile()
        proof.operations['pack'] = 1
        self.assertFalse(proof.complete())
        proof.owner = SimpleNamespace(folder=Path('/tmp/test'))
        proc = SimpleNamespace(returncode=None, pid=4)
        import sys
        import os
        args = [sys.executable, '-m', 'shared.material_export_worker',
                '/tmp/test/material-exports/export-1', str(os.getpid())]
        proof.external = 1
        proof.child(SimpleNamespace(f_locals={'args':args, 'self':proc}))
        self.assertFalse(proof.complete())
        proc.returncode = 0
        self.assertTrue(proof.complete())
        proc.returncode = 1
        self.assertFalse(proof.complete())

    def test_transfer_cancel_must_actually_terminate_and_reap_the_original_child(self):
        proof = self.profile()
        proof.selector = 'test_real_remote_transfer_cancel_kills_child_and_releases_capacity'
        self.assertFalse(proof.complete())
        child = SimpleNamespace(pid=9, returncode=0)
        proof.external = proof.operations['pack'] = 1
        proof.children.append(('pack', child))
        proof.terminated.add(9)
        self.assertFalse(proof.complete())
        child.returncode = -15
        self.assertTrue(proof.complete())
        proof.terminated = {8}
        self.assertFalse(proof.complete())

    def test_restore_requires_exact_admin_and_closed_lifetime(self):
        proof = self.profile()
        proof.owner = SimpleNamespace(admin=object(), name='source')
        proof.selector = next(k for k,v in RESTORES.items() if v=='export_restore')
        target = 'xiaobai_claim_check_export_restore_1234abcd'
        proof.statement(proof.owner.admin, f'CREATE DATABASE `{target}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        proof.statement(SimpleNamespace(db=target.encode()), 'SELECT 1')
        self.assertFalse(proof.complete())
        proof.statement(proof.owner.admin, f'DROP DATABASE `{target}`')
        self.assertTrue(proof.complete())
        proof.statement(SimpleNamespace(db=target.encode()), 'SELECT 2')
        self.assertFalse(proof.complete())

    def test_rejection_needs_the_exact_observed_sequence(self):
        proof = self.profile()
        proof.selector = next(iter(HTTP))
        self.assertFalse(proof.complete())
        proof.statuses = list(HTTP[proof.selector])
        proof.http = len(proof.statuses)
        self.assertTrue(proof.complete())
        proof.statuses[0] = 500
        self.assertFalse(proof.complete())
