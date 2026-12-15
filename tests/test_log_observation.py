"""Synthetic log contracts, not proof of provider or user-task success."""

import json
import tempfile
from pathlib import Path
import unittest

from scripts import observe_logs as observer


def records(*rows):
    return b''.join(json.dumps(row).encode() + b'\n' for row in rows)


class LogObservation(unittest.TestCase):
    def test_outcome_and_unknown_signals_survive_later_success(self):
        for field in ('status', 'outcome'):
            for state in ('failed', 'error', 'interrupted', 'timed_out', 'unknown'):
                with self.subTest(field=field, state=state):
                    report = observer.summarize_log_chunk(records(
                        {'event': 'tool.end', 'operation': 'Write', field: state},
                        {'event': 'sandbox.tool_summary', field: state},
                        {'event': 'job.end', 'status': 'completed', 'outcome': 'completed'}))
                    self.assertEqual(report['errors'], {'tool.end': 1, 'sandbox.tool_summary': 1})
                    signal = ('unknown_' if state == 'unknown' else 'failed_') + field
                    self.assertEqual(report['samples'][0]['signals'], [signal])
                    self.assertEqual(report['samples'][0][field], state)

    def test_explicit_severity_on_neutral_events(self):
        for field, values in (('level', ('ERROR', 'critical', 'Fatal')),
                              ('levelname', ('ERROR', 'CRITICAL', 'FATAL')),
                              ('severity', ('error', 'critical', 'fatal')),
                              ('levelno', (40, 50, '40'))):
            for value in values:
                with self.subTest(field=field, value=value):
                    report = observer.summarize_log_chunk(records(
                        {'event': 'operation.end', field: value}))
                    self.assertEqual(report['samples'][0]['signals'], ['error_severity'])
        report = observer.summarize_log_chunk(records(
            {'event': 'operation.end', 'level': 'ERROR', 'levelname': 'ERROR', 'levelno': 40}))
        self.assertEqual(report['samples'][0]['signals'], ['error_severity'])

    def test_normal_states_and_untrusted_outcome_or_severity(self):
        rows = [{'event': 'operation.end', 'status': state, 'outcome': state}
                for state in ('accepted', 'started', 'running', 'completed', 'cancelled', 'pending')]
        rows.extend({'event': 'operation.end', field: value}
                    for field in ('outcome', 'status', 'level', 'levelname', 'severity', 'levelno')
                    for value in (None, [], {}, True, 'password:private', 10**100, -1, 'INFO', 30))
        self.assertEqual(observer.summarize_log_chunk(records(*rows))['errors'], {})
        report = observer.summarize_log_chunk(records(
            {'event': 'operation.end', 'error_code': 'invalid_input',
             'outcome': 'private', 'level': 'private', 'severity': {'private': 'secret'}}))
        self.assertNotIn('private', json.dumps(report))

    def test_structured_error_on_neutral_event_survives_later_success(self):
        report = observer.summarize_log_chunk(records(
            {'event': 'mcp.end', 'operation': 'plan_init', 'error_code': 'invalid_input',
             'error_phase': 'input_validation'},
            {'event': 'mcp.end', 'operation': 'plan_init'},
            {'event': 'turn.end', 'status': 'completed'}))
        self.assertEqual(report['errors'], {'mcp.end': 1})
        self.assertEqual(report['samples'][0]['error_code'], 'invalid_input')
        self.assertEqual(report['samples'][0]['signals'], ['error_code'])
        self.assertNotIn('turn.end', report['errors'])

    def test_other_operation_and_error_type_do_not_depend_on_incident(self):
        report = observer.summarize_log_chunk(records(
            {'event': 'archive.collect.end', 'operation': 'inventory_scan',
             'error_code': 'collection_unavailable', 'error_type': 'ConnectionError'}))
        self.assertEqual(report['errors'], {'archive.collect.end': 1})
        self.assertEqual(report['samples'][0]['signals'], ['error_code', 'error_type'])

    def test_http_exit_status_and_incomplete_response_are_visible(self):
        for row, signal in (
            ({'status': 503}, 'http_status'), ({'status': '429'}, 'http_status'),
            ({'returncode': 2}, 'returncode'), ({'exit_code': '-9'}, 'exit_code'),
            ({'status': 'interrupted'}, 'failed_status'), ({'ok': False}, 'explicit_failure'),
            ({'success': False}, 'explicit_failure'), ({'isError': True}, 'explicit_failure'),
            ({'is_error': True}, 'explicit_failure'),
            ({'status': 200, 'response_complete': False}, 'incomplete_response')):
            with self.subTest(row=row):
                report = observer.summarize_log_chunk(records({'event': 'operation.end', **row}))
                self.assertIn(signal, report['samples'][0]['signals'])

    def test_success_and_normal_control_fields_are_not_failures(self):
        report = observer.summarize_log_chunk(records(
            {'event': 'operation.end', 'status': 200, 'error_code': None, 'error_type': '',
             'returncode': 0, 'exit_code': '0', 'ok': True, 'success': True,
             'isError': False, 'response_complete': True, 'retryable': True},
            {'event': 'turn.end', 'status': 'completed'},
            {'event': 'provider.end', 'status': 'accepted'}))
        self.assertEqual(report['errors'], {})

    def test_legacy_event_names_and_malformed_records_remain_visible(self):
        report = observer.summarize_log_chunk(
            records({'event': 'dependency.timeout'}, [], None) + b'Traceback private detail\n\xff\n')
        self.assertEqual(report['errors'], {'dependency.timeout': 1})
        self.assertEqual(report['tracebacks'], 1)
        self.assertEqual(report['malformed_lines'], 4)
        self.assertNotIn('private detail', json.dumps(report))

    def test_sample_privacy_and_cardinality_budgets(self):
        rows = [{'event': f'operation_{i}.end', 'error_code': 'invalid_input',
                 'message': 'private message', 'arguments': {'secret': 'private credential'},
                 'error_type': 'password=private', 'operation': '/private/path',
                 'status': 'password:private'}
                for i in range(observer.MAX_LABELS + 50)]
        report = observer.summarize_log_chunk(records(*rows))
        self.assertEqual(sum(report['errors'].values()), len(rows))
        self.assertLessEqual(len(report['errors']), observer.MAX_LABELS + 1)
        self.assertEqual(len(report['samples']), observer.MAX_SAMPLES)
        self.assertNotIn('private', json.dumps(report))

    def test_untrusted_numeric_and_http_fields_cannot_break_or_leak_summary(self):
        report = observer.summarize_log_chunk(records(
            {'event': 'http.server.end', 'error_code': 'invalid_input',
             'status': 'password:private', 'duration_ms': 10**400, 'ts': float('inf')},
            {'event': 'cli.end', 'exit_code': -(10**400)}))
        self.assertEqual(report['http_status'], {'_invalid': 1})
        self.assertEqual(sum(report['errors'].values()), 2)
        self.assertNotIn('duration_ms', report['samples'][0])
        self.assertNotIn('ts', report['samples'][0])
        self.assertNotIn('exit_code', report['samples'][1])
        self.assertNotIn('private', json.dumps(report))

    def test_chunk_limits_and_trailing_partial_record(self):
        complete = records({'event': 'mcp.end', 'error_code': 'invalid_input'})
        raw = complete + b'{"event":'
        self.assertEqual(observer.complete_prefix(raw), complete)
        for invalid in (raw, b'x' * observer.MAX_CHUNK_BYTES,
                        b'x' * (observer.MAX_CHUNK_BYTES + 1)):
            with self.subTest(size=len(invalid)), self.assertRaises(observer.ObservationError):
                observer.summarize_log_chunk(invalid)

    def test_real_file_cursor_does_not_repeat_consumed_error(self):
        data = Path(__file__).resolve().parents[1] / '.data'
        data.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='log-observation-', dir=data) as directory:
            path = Path(directory) / 'events.jsonl'
            error = records({'event': 'operation.end', 'error_code': 'input_invalid'})
            path.write_bytes(error + b'{"event":')
            with path.open('rb') as stream:
                chunk = observer.complete_prefix(stream.read(observer.MAX_CHUNK_BYTES))
            self.assertEqual(observer.summarize_log_chunk(chunk)['errors'], {'operation.end': 1})
            offset = len(chunk)
            with path.open('ab') as stream:
                stream.write(b'"turn.end","status":"completed"}\n')
            with path.open('rb') as stream:
                stream.seek(offset)
                chunk = observer.complete_prefix(stream.read(observer.MAX_CHUNK_BYTES))
            self.assertEqual(observer.summarize_log_chunk(chunk)['errors'], {})
            self.assertEqual(offset + len(chunk), path.stat().st_size)


if __name__ == '__main__':
    unittest.main()
