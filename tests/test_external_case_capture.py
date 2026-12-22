"""Observe only current isolated suites. Reconciliation uses direct order proofs."""
from types import SimpleNamespace
import sys
import unittest

from external_case_capture import ExternalProfile, DOMAINS, SQL_CASES, DDL


class ExternalObservation(unittest.TestCase):
    def proof(self, selector):
        capture = ExternalProfile(self.proof)
        capture.selector = selector
        capture.database = b'xiaobai_claim_check_provider_delete_fedcba8123'
        capture.methods = capture.statements = capture.assertions = 1
        return capture

    def test_unknown_selector_cannot_certify_external_probes(self):
        self.assertFalse(self.proof('retired_external_selector').complete())

    def test_migration_requires_the_actual_operation(self):
        capture = self.proof(DDL)
        capture.statements = 0
        self.assertFalse(capture.complete())
        capture.operations['migration'] = 1
        self.assertTrue(capture.complete())
        capture.operations['migration'] += 1
        self.assertFalse(capture.complete())

    def test_no_child_program_can_supply_direct_receipts(self):
        for selector in SQL_CASES:
            capture = self.proof(selector)
            self.assertTrue(capture.complete())
            proc = SimpleNamespace(pid=91,returncode=0)
            capture.external = 1
            capture.child(SimpleNamespace(f_locals=dict(args=[sys.executable,'-c','pass'],self=proc)))
            self.assertFalse(capture.children)
            self.assertFalse(capture.complete())
            capture.children.append(('query',proc))
            self.assertFalse(capture.complete())

    def test_six_unique_processes_release_both_domains(self):
        capture = self.proof(DOMAINS)
        capture.statements = 0
        capture.assertions = 8
        capture.database = b'xiaobai_claim_check_v4_discovery_0000000000'
        procs = [SimpleNamespace(pid=n+1,exitcode=0) for n in range(6)]
        capture.spawned = [('reserve',p) for p in procs]
        capture.domains = list(zip(['image']*3+['video']*3,procs))
        self.assertTrue(capture.complete())
        procs[5].exitcode = None
        self.assertFalse(capture.complete())
        procs[5].exitcode = 0
        procs[5].pid = 1
        self.assertFalse(capture.complete())
