from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from request_case_capture import RequestProfile, install, review_api_logs


class RequestChecks(unittest.TestCase):
    def profile(self):
        proof = RequestProfile(self.profile)
        proof.database = b'xiaobai_claim_check_expand_owned'
        proof.methods = proof.assertions = proof.statements = 1
        return proof

    def test_thread_exit_is_required_and_bounded(self):
        import threading
        from request_case_capture import wait_for_shutdown
        stop = threading.Event()
        worker = threading.Thread(target=stop.wait, args=(3,))
        worker.start()
        try:
            self.assertFalse(wait_for_shutdown(timeout=0.01))
            stop.set()
            self.assertTrue(wait_for_shutdown())
        finally:
            stop.set()
            worker.join(timeout=1)

    def test_requires_single_method_owned_sql_and_no_unreviewed_calls(self):
        self.assertTrue(self.profile().complete())
        for field, value in (('statements',0), ('statements',100001), ('methods',2), ('tools',1),
                             ('external',1), ('assertions',0), ('active',True),('database',None)):
            proof = self.profile()
            setattr(proof,field,value)
            self.assertFalse(proof.complete(), field)
        proof = self.profile()
        proof.statement(Mock(db=b'not_the_fixture'), 'SELECT 1')
        self.assertFalse(proof.complete())
        with self.assertRaises(ValueError):
            install(RequestChecks)

    def test_credential_rejection_needs_actual_http_and_auth_and_zero_sql(self):
        proof = self.profile()
        proof.selector = 'test_missing_and_invalid_credentials_do_not_query_any_dependency'
        proof.statements = 0
        proof.http = 6
        proof.responses = [401] * 6
        self.assertFalse(proof.complete())
        proof.auth = 1
        self.assertTrue(proof.complete())
        proof.responses[0] = 503
        self.assertFalse(proof.complete())
        proof.responses[0] = 401
        proof.statements = 1
        self.assertFalse(proof.complete())
        proof.statements = proof.http = 0
        self.assertFalse(proof.complete())

    def test_child_log_needs_full_lifecycle_and_no_tool_or_error(self):
        start = b'Application startup complete.\n'
        end = b'Application shutdown complete.\n'
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            for name in ('a.log','b.log'):
                (folder / name).write_bytes(start + end)
            self.assertEqual(len(review_api_logs(folder)), 2)
            for invalid in (start, end, end + start, start + b'ERROR\n' + end,
                            start + b'{"event":"mcp.start"}\n' + end, start + b'x' * 262144 + end):
                (folder / 'b.log').write_bytes(invalid)
                with self.assertRaises(AssertionError):
                    review_api_logs(folder)

    def test_cross_api_requires_both_child_exits(self):
        import subprocess
        proof = self.profile()
        proof.selector = 'test_cross_api_retry_does_not_duplicate_original_submission'
        proof.owner = Mock(api_log_reviews=['first', 'second'])
        proof.children = [Mock(spec=subprocess.Popen,pid=pid,returncode=0) for pid in (11,12)]
        proof.external, proof.http = 2, 7
        proof.responses = [200,200,201,202,202,200,200]
        self.assertTrue(proof.complete())
        proof.children[0].returncode = None
        self.assertFalse(proof.complete())
        proof.children[0].returncode = 0
        proof.children[1].pid = 11
        self.assertFalse(proof.complete())
        proof.children[1].pid = 12
        proof.unknown_child = True
        self.assertFalse(proof.complete())
