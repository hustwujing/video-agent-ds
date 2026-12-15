import unittest

from shared import sandbox_issues


class PythonIssueBoundary(unittest.TestCase):
    def test_unknown_and_malformed_exception_types_never_reach_public_message(self):
        for kind in ([], {}, 'PrivateError', 'TypeError: private-canary'):
            value = {'code': 'script_python_error', 'exception_type': kind}
            self.assertNotIn('exception_type', sandbox_issues.diagnostic(value))
            self.assertEqual(sandbox_issues.public(value)['message'], 'Python 脚本执行失败')

    def test_unknown_final_exception_does_not_reuse_prior_type(self):
        value = sandbox_issues.classify('TypeError: prior\nPrivateError: current', 1)
        self.assertEqual(value['code'], 'script_command_failed')


if __name__ == '__main__': unittest.main()
