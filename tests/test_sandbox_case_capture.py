"""Negative controls for sandbox SDK and remote identity evidence."""
import unittest
from types import SimpleNamespace
from sandbox_case_capture import SandboxProfile, PARENT, PROBES, CONTROL


class SandboxObservation(unittest.TestCase):
    def profile(self, selector):
        p = SandboxProfile(self.profile)
        p.selector = selector
        p.database = b'xiaobai_claim_check_provider_delete_1234567890'
        p.methods = p.assertions = 1
        return p

    def test_real_control_requires_one_local_server_delete_then_get(self):
        p = self.profile(CONTROL)
        url = 'http://127.0.0.1:15000'
        p.children = [('control',SimpleNamespace(pid=1,returncode=0))]
        p.external = 1
        p.requests = [('do_DELETE',url),('do_GET',url)]
        self.assertTrue(p.complete())
        p.requests.reverse()
        self.assertFalse(p.complete())
        p.requests = [('do_DELETE',url),('do_GET',url+'1')]
        self.assertFalse(p.complete())

    def test_crash_requires_original_request_and_killed_parent(self):
        p = self.profile(PARENT)
        p.creates = True
        url = 'http://127.0.0.1:12345'
        p.external = 1
        proc = SimpleNamespace(pid=123, returncode=-9)
        p.children = [('parent',proc)]
        p.requests = [('do_POST',url)]
        metadata = {'job_id':'1'*32,'allocation_token':'2'*32}
        p.endpoints = {url:[('/sandboxes', {'metadata':metadata})]}
        self.assertTrue(p.complete())
        proc.returncode = 0
        self.assertFalse(p.complete())
        proc.returncode = -9
        metadata['job_id'] = 'a'*32
        self.assertFalse(p.complete())
        metadata['job_id'] = '1'*32
        p.requests.append(('do_POST',url))
        self.assertFalse(p.complete())

    def test_creation_error_must_match_the_original_http_token(self):
        p = self.profile('controlled')
        p.jobs.add('original')
        p.endpoints = {'loopback':[('/sandboxes',dict(metadata=dict(job_id='original',allocation_token='first')))]}
        observer = SimpleNamespace(rows=[{}],complete=lambda:True,
                                   sandbox_events=[('sandbox.create.failed','original','first',None)])
        self.assertTrue(p.verified_faults(observer))
        observer.sandbox_events[0] = ('sandbox.create.failed','original','other',None)
        self.assertFalse(p.verified_faults(observer))

    def test_both_control_probes_need_process_group_cleanup(self):
        p = self.profile(PROBES)
        p.children = [('timeout',SimpleNamespace(pid=11,returncode=-15)),
                      ('flood',SimpleNamespace(pid=12,returncode=-15))]
        p.external = 2
        p.terminated = {11,12}
        self.assertTrue(p.complete())
        p.terminated.remove(11)
        self.assertFalse(p.complete())
        p.terminated.add(11)
        p.children[0][1].returncode = 0
        self.assertFalse(p.complete())
