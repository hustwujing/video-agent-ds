"""Ordinary component regression with an owned MCP subprocess, not a real-machine case.

No manifest identity or unified acceptance claim is created. Three deliberately
failing local scripts test diagnostics only; no cloud service or task is run.
"""
import unittest

import check_code_tool_diagnostics as component


class BarePythonMCP(unittest.TestCase):
    exchange = component.CodeToolDiagnostics.exchange

    def test_bare_assertion_and_value_error_keep_original_mcp_failure_and_line(self):
        values, issues = self.exchange([
            {'code': 'value=1\nassert value==2'},
            {'code': 'value=1\nraise ValueError'},
            {'code': "raise AssertionError('explicit assertion reason')"},
        ])
        self.assertEqual([row['exit_code'] for row in values], [1, 1, 1])
        self.assertEqual([row['code'] for row in issues], ['script_python_error'] * 3)
        self.assertEqual([row['exception_type'] for row in issues], ['AssertionError', 'ValueError', 'AssertionError'])
        self.assertEqual([row['line'] for row in issues], [2, 2, 1])
        self.assertIn('explicit assertion reason', values[2]['stderr'])
        self.assertTrue(all('Traceback' in row['stderr_tail'] for row in issues))


if __name__ == '__main__': unittest.main(verbosity=2)
