import json
import unittest

from shared import telemetry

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


    def test_known_exception_types_with_and_without_messages_keep_current_script_line(self):
        for kind in sandbox_issues.PYTHON_FAILURES:
            for suffix in ('', ': private failure message', ':'):
                with self.subTest(kind=kind, suffix=suffix):
                    text = ('Traceback (most recent call last):\n'
                            '  File "/workspace/edit/work/script.py", line 19, in <module>\n'
                            '    sensitive_variable.call()\n'
                            '  File "/usr/lib/python/json/encoder.py", line 317, in default\n'
                            + kind + suffix + '\n')
                    value = sandbox_issues.python_issue({'stderr_tail': text})
                    self.assertEqual(value, {'exception_type': kind, 'line': 19})
                    public = sandbox_issues.public({'code': 'script_python_error', **value})
                    self.assertIn('第 19 行', public['message'])
                    self.assertNotIn('private', json.dumps(public))
                    self.assertNotIn('sensitive_variable', json.dumps(public))
                    self.assertNotIn('/workspace', json.dumps(public))

    def test_bare_exception_requires_traceback_or_exact_frame_not_shell_words(self):
        for output in ('AssertionError', 'AssertionError ignored', 'bash: AssertionError: command not found',
                       'echo AssertionError', '    AssertionError', 'Error: external tool rejected input'):
            with self.subTest(output=output):
                self.assertEqual(sandbox_issues.python_issue({'stderr_tail': output}), {})
        result = sandbox_issues.classify('bash: AssertionError: command not found', 127)
        self.assertEqual(result, {'code': 'script_command_missing'})
        self.assertEqual(sandbox_issues.classify('ffmpeg: invalid input data', 1),
                         {'code': 'script_command_failed', 'exit_code': 1})

    def test_truncated_traceback_keeps_complete_tail_but_never_guesses_cut_exception(self):
        prefix = 'irrelevant output\n' * 10000
        frame = '  File "<stdin>", line 7, in <module>\n'
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': prefix + frame + 'AssertionError\n'}),
                         {'exception_type': 'AssertionError', 'line': 7})
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': frame + 'AssertionErr'}), {})
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail':
            'TypeError: old\nTraceback (most recent call last):\n' + frame + 'AssertionErr'}), {})
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': 'Traceback (most recent call last):\nValueError'}),
                         {'exception_type': 'ValueError'})

    def test_last_exception_uses_its_own_frames_and_unknown_type_never_reuses_prior(self):
        first = ('Traceback (most recent call last):\n'
                 '  File "/workspace/edit/old.py", line 93, in <module>\nTypeError: first\n')
        second = ('During handling of the above exception, another exception occurred:\n\n'
                  'Traceback (most recent call last):\n'
                  '  File "/usr/lib/library.py", line 12, in fallback\nAssertionError\n')
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': first + second}),
                         {'exception_type': 'AssertionError', 'line': 12})
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': first + 'ValueError: current'}),
                         {'exception_type': 'ValueError'})
        self.assertEqual(sandbox_issues.python_issue({'stderr_tail': first + second.replace('AssertionError', 'PrivateError')}), {})

    def test_redacted_paths_preserve_only_numeric_public_location_and_private_tail(self):
        original = ('Traceback (most recent call last):\n'
                    '  File "[REDACTED]", line 41, in <module>\n'
                    '    private_source_variable()\nAssertionError: password=private-canary\n')
        scrubbed = telemetry.scrub({'stderr_tail': original})
        classified = sandbox_issues.classify(scrubbed['stderr_tail'], 1)
        self.assertEqual((classified['code'], classified['exception_type'], classified['line']),
                         ('script_python_error', 'AssertionError', 41))
        diagnostic = sandbox_issues.diagnostic({**classified, **scrubbed})
        self.assertEqual(diagnostic['stderr_tail'], scrubbed['stderr_tail'])
        self.assertNotIn('private-canary', json.dumps(diagnostic))
        public = sandbox_issues.public(diagnostic)
        self.assertEqual(public['message'], '脚本的数据检查未通过（第 41 行）')
        for sensitive in ('private_source_variable', 'REDACTED', 'password', 'Traceback'):
            self.assertNotIn(sensitive, json.dumps(public))

    def test_line_bounds_and_specialized_exit_codes_remain_unchanged(self):
        for line in ('0', '100001', '1234567'):
            value = sandbox_issues.python_issue({'stderr_tail':
                f'Traceback (most recent call last):\n  File "<stdin>", line {line}\nAssertionError'})
            self.assertEqual(value, {'exception_type': 'AssertionError'})
        text = 'Traceback (most recent call last):\n  File "<stdin>", line 2\nAssertionError'
        self.assertEqual(sandbox_issues.classify(text, 124), {'code': 'script_timeout'})
        self.assertEqual(sandbox_issues.classify(text, 127), {'code': 'script_command_missing'})


if __name__ == '__main__': unittest.main()
