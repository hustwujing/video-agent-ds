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

    def test_command_diagnostics_from_real_encoder_across_both_streams(self):
        import subprocess
        run = subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=s=64x64:d=1',
            '-frames:v','1','-threads','1','-c:v','libx264','-profile:v','high','-crf','0','-f','null','-'],
            timeout=10, capture_output=True, text=True)
        self.assertNotEqual(run.returncode,0)
        for stream in ('stderr_tail','stdout_tail'):
            value = sandbox_issues.diagnostic(dict(sandbox_issues.classify(run.stderr,run.returncode),
                                                  **{stream:'private-canary\nstderr tail: '+run.stderr}))
            safe = sandbox_issues.safe_failure(value)
            self.assertEqual(safe,dict(code='script_command_failed',command_reason='x264_high_lossless'))
            self.assertEqual(sandbox_issues.safe_failure(safe),safe)
            message = sandbox_issues.public(value)['message']
            self.assertIn('High Profile',message)
            self.assertNotIn('private',message)

    def test_command_evidence_does_not_leak_or_resolve_conflicting_indicators(self):
        for text, reason in (("Unknown encoder 'private'",'unknown_encoder'),
                             ("No such filter: 'private'",'unknown_filter'),
                             ("Stream map '0:a' matches no streams.",'missing_stream'),
                             ('private: No space left on device','storage_full')):
            value = dict(code='script_command_failed',stderr_tail=text)
            self.assertEqual(sandbox_issues.safe_failure(value)['command_reason'],reason)
            self.assertNotIn('private',str(sandbox_issues.public(value)))
        check = dict(code='script_command_failed',stdout_tail='RESULT: FAILED: private')
        self.assertEqual(sandbox_issues.safe_failure(check),dict(code=check['code'],reported_check_failure=True))
        for detail in (dict(command_reason='private'),dict(command_reason=[]),
                       dict(stderr_tail="Unknown encoder 'private'",stdout_tail="No such filter: 'unknown'")):
            self.assertEqual(sandbox_issues.safe_failure(dict(code='script_command_failed',**detail)),
                             dict(code='script_command_failed'))

    def test_probe_fields_preserve_bounded_private_measurements_only(self):
        base = dict(code='script_python_error',exception_type='AssertionError',line=8)
        for metric, expected, actual in (
                ('duration_sec','4','7.917'), ('decoded_video_frames','48','95'),
                ('audio_sample_rate','48000','44100'), ('pixel_format','yuv420p','nv12'),
                ('rgb_alpha_zero_count','0','1680'), ('hidden_rgb_pixels','0','123'),
                ('zero_alpha_pixels','1680','1679'), ('nonzero_alpha_pixels','0','1'),
                ('video_codec','h264','hevc'), ('audio_codec','aac','opus'), ('color_range','tv','missing')):
            tail = f'AssertionError: {metric}: expected={expected} actual={actual}'
            issue = sandbox_issues.diagnostic(dict(base,stderr_tail='private text\n'+tail))
            detail = sandbox_issues.safe_failure(issue)
            self.assertEqual(detail,dict(base,metric=metric,expected=expected,actual=actual))
            self.assertEqual(sandbox_issues.safe_failure(detail),detail)
            self.assertEqual(sandbox_issues.public(issue),sandbox_issues.public(base))
        for metric, expected, actual in (
                ('private','tv','missing'), ('color_range','private','missing'),
                ('color_range','tv','private'), ('color_range','tv','h264'),
                ('color_range','1','2'), ('duration_sec','tv','missing'), ('pixel_format','tv',[])):
            self.assertEqual(sandbox_issues.safe_failure(
                dict(base,metric=metric,expected=expected,actual=actual)),base)

    def test_numeric_conversion_hides_the_untrusted_input_and_checks_final_exception(self):
        issue = dict(code='script_python_error',exception_type='ValueError',line=6,
                     stderr_tail="ValueError: could not convert string to float: 'private,'")
        detail = sandbox_issues.safe_failure(issue)
        self.assertTrue(detail['numeric_conversion'])
        self.assertEqual(sandbox_issues.safe_failure(detail),detail)
        self.assertIn('转换为数字',sandbox_issues.public(issue)['message'])
        self.assertNotIn('private',str(detail))
        issue['stderr_tail'] += '\nValueError: private'
        self.assertNotIn('numeric_conversion',sandbox_issues.safe_failure(issue))

    def test_only_exact_empty_numeric_fields_have_an_empty_input_diagnostic(self):
        for message in ("could not convert string to float", "invalid literal for int() with base 10"):
            issue = dict(code='script_python_error',exception_type='ValueError',line=132,
                         stderr_tail=f"ValueError: {message}: ''")
            detail = sandbox_issues.safe_failure(issue)
            self.assertTrue(detail['empty_numeric_input'])
            self.assertEqual(sandbox_issues.safe_failure(detail),detail)
            self.assertEqual(sandbox_issues.public(detail)['message'],'脚本读取到空字段，无法转换为数字（第 132 行）')
            issue.update(stderr_tail=f"ValueError: {message}: 'private'",empty_numeric_input=True)
            self.assertNotIn('empty_numeric_input',sandbox_issues.safe_failure(issue))
            self.assertNotIn('private',str(sandbox_issues.public(issue)))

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
