"""Lifecycle observations must reject other local commands and unowned endpoints."""
from types import SimpleNamespace
import sys
import unittest

from external_case_capture import ExternalProfile, NO_HOME, DOMAINS, CLAIM, PROBES


class ExternalObservation(unittest.TestCase):
    def proof(self, selector):
        capture = ExternalProfile(self.proof)
        capture.selector = selector
        capture.database = b'xiaobai_claim_check_provider_delete_fedcba8123'
        capture.methods = capture.statements = capture.assertions = 1
        return capture

    def test_unowned_cli_call_is_never_a_probe(self):
        capture = self.proof(NO_HOME)
        capture.external = 1
        base = 'http://127.0.0.1:21003/api'
        capture.target = (base,'id',['/id'])
        env = dict(UPDREAM_BASE_URL=base,UPDREAM_NO_TELEMETRY='1')
        proc = SimpleNamespace(pid=1,returncode=1)
        from shared.runtime_config import value
        cmd = ['updream','--timeout-http',str(value('EXTERNAL_RECONCILE_REQUEST_SECONDS'))+'s','task','get','id']
        for args, overrides in ((cmd[:-1]+['other'],{}), (['updream','generate','video'],{}),
                                (cmd,{'HOME':'/tmp'}), (cmd,{'UPDREAM_BASE_URL':'https://example.invalid'})):
            capture.child(SimpleNamespace(f_locals=dict(args=args,env={**env,**overrides},self=proc)))
            self.assertFalse(capture.children)
        capture.child(SimpleNamespace(f_locals=dict(args=cmd,env=env,self=proc)))
        self.assertEqual(capture.children,[('nohome',proc)])
        self.assertFalse(capture.complete())

    def test_lost_claim_requires_exact_program_and_observed_exit(self):
        capture = self.proof(CLAIM)
        proc = SimpleNamespace(pid=91,returncode=None)
        capture.external = 1
        cmd = [sys.executable,*PROBES[CLAIM][0][1]]
        capture.child(SimpleNamespace(f_locals=dict(args=cmd+['extra'],self=proc)))
        self.assertFalse(capture.complete())
        capture.child(SimpleNamespace(f_locals=dict(args=cmd,self=proc)))
        self.assertFalse(capture.complete())
        proc.returncode = 0
        self.assertTrue(capture.complete())

    def test_only_owned_generation_input_archive_is_allowed(self):
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from external_case_capture import ARCHIVE
        with tempfile.TemporaryDirectory() as folder, patch('shared.settings.DATA',Path(folder)):
            parent = Path(folder)/'generation-input-check'
            parent.mkdir()
            request = parent/'.transfer-request.json'
            args = [sys.executable,'-m','shared.storyboard_storage',str(request),str(parent/'.transfer-response.json')]
            for operation,pid,expected in [('get',os.getpid(),False),('put',0,False),('put',os.getpid(),True)]:
                capture = self.proof(sorted(ARCHIVE)[0])
                capture.external = 1
                request.write_text(json.dumps(dict(generation_input=True,action=operation,parent_pid=pid,
                                                   path=str(parent/'input.json'))))
                capture.child(SimpleNamespace(f_locals=dict(args=args,self=SimpleNamespace(pid=11,returncode=0))))
                self.assertEqual(capture.complete(),expected)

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
