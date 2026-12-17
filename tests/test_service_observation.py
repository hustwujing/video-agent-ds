"""Service observation contracts; synthetic samples do not prove live recovery."""

import subprocess
import unittest
from unittest.mock import patch

from scripts import observe_services as observer
from shared import process


def sample(unit='example-worker.service', **changes):
    return {'Id': unit, 'LoadState': 'loaded', 'ActiveState': 'active',
            'SubState': 'running', 'MainPID': '100', 'NRestarts': '0',
            'InvocationID': 'a' * 32, 'ExecMainStartTimestampMonotonic': '1000',
            'ExecMainStartTimestamp': 'first start', 'Result': 'success', **changes}


class ServiceObservation(unittest.TestCase):
    def test_inventory_detects_extra_role_instance_and_missing_expected_one(self):
        units=('owned-worker.service','owned-worker@2.service')
        result=subprocess.CompletedProcess([],0,b'owned-worker.service loaded active running owned\n'
            b'owned-worker@1.service loaded active running owned\n',b'')
        with patch.object(observer.process,'run',return_value=result) as run:
            report=observer.collect_inventory(units)
        self.assertEqual(report['unexpected_units'],['owned-worker@1.service'])
        self.assertEqual(report['missing_active_units'],['owned-worker@2.service'])
        self.assertEqual(run.call_args.kwargs['timeout'],10)
        self.assertEqual(run.call_args.kwargs['output_limit'],observer.MAX_OUTPUT_BYTES)
        self.assertIn('owned-worker@*.service',run.call_args.args[0])

    def test_inventory_malformed_or_unbounded_results_cannot_report_healthy(self):
        for raw in (b'unrelated.service loaded active running\n',
                    b'owned-worker.service loaded active running\n'*65,
                    b'owned-worker.service loaded active running\n'*2):
            with patch.object(observer.process,'run',return_value=subprocess.CompletedProcess([],0,raw,b'')), \
                    self.assertRaises(observer.ObservationError):
                observer.collect_inventory(('owned-worker.service',))

    def compare(self, before, after):
        units = tuple(dict.fromkeys(row['Id'] for row in before + after))
        return observer.compare_services(after, before, units)

    def test_explicit_restart_with_zero_automatic_restarts(self):
        before = sample()
        after = sample(MainPID='200', InvocationID='b' * 32,
                       ExecMainStartTimestampMonotonic='2000')
        report = self.compare([before], [after])
        self.assertEqual(report['transitions'][0]['signals'], ['activation_changed'])
        self.assertEqual(report['automatic_restart_counts'], {})
        self.assertEqual(self.compare([after], [after])['transitions'], [])

    def test_second_role_and_reused_pid_are_detected(self):
        for unit in ('different-api.service', 'different-indexer@3.service'):
            with self.subTest(unit=unit):
                before = sample(unit)
                after = sample(unit, InvocationID='c' * 32)
                self.assertEqual(self.compare([before], [after])['transitions'][0]
                                 ['signals'], ['activation_changed'])

    def test_legacy_samples_fall_back_without_fabricating_counts(self):
        before = sample()
        before.pop('InvocationID')
        after = sample(InvocationID='b' * 32, ExecMainStartTimestampMonotonic='3000')
        self.assertEqual(self.compare([before], [after])['transitions'][0]
                         ['signals'], ['process_start_changed'])
        before.pop('ExecMainStartTimestampMonotonic')
        after['MainPID'] = '300'
        self.assertEqual(self.compare([before], [after])['transitions'][0]
                         ['signals'], ['process_changed'])
        after['MainPID'] = before['MainPID']
        self.assertEqual(self.compare([before], [after])['transitions'], [])

    def test_first_sample_is_baseline_and_missing_unit_is_unhealthy(self):
        row = sample()
        report = observer.compare_services([row], [], (row['Id'], 'absent.service'))
        self.assertEqual(report['baseline_units'], [row['Id']])
        self.assertEqual(report['transitions'], [])
        self.assertEqual(report['missing_units'], ['absent.service'])
        self.assertEqual(report['unhealthy_units'], ['absent.service'])

    def test_stop_failure_start_and_counter_reset_are_visible(self):
        before = sample(NRestarts='3')
        stopped = sample(ActiveState='failed', SubState='failed', MainPID='0',
                         InvocationID='', NRestarts='0', Result='exit-code')
        report = self.compare([before], [stopped])
        self.assertEqual(report['unhealthy_units'], [before['Id']])
        self.assertEqual(set(report['transitions'][0]['signals']),
                         {'process_stopped', 'state_changed', 'automatic_restart_counter_changed'})
        restarted = sample(InvocationID='d' * 32, MainPID='400')
        self.assertIn('process_started', self.compare([stopped], [restarted])
                      ['transitions'][0]['signals'])
        automatic = sample(NRestarts='4')
        report = self.compare([before], [automatic])
        self.assertEqual(report['automatic_restart_counts'], {before['Id']: 4})
        self.assertEqual(report['transitions'][0]['signals'],
                         ['automatic_restart_counter_changed'])

    def test_incomplete_duplicate_unexpected_and_oversized_snapshots_fail(self):
        row = sample()
        raw = '\n'.join(f'{key}={value}' for key, value in row.items())
        self.assertEqual(observer.parse_services(raw, (row['Id'],)), [row])
        for invalid in (raw + '\n\n' + raw, raw.replace('MainPID=100\n', ''),
                        raw.replace('MainPID=100', 'MainPID=bad'),
                        raw.replace(row['Id'], 'unrequested.service'),
                        'x' * (observer.MAX_OUTPUT_BYTES + 1)):
            with self.subTest(invalid=invalid[:40]), self.assertRaises(observer.ObservationError):
                observer.parse_services(invalid, (row['Id'],))
        for units in (('*.service',), ('--all',), ('a.service',) * 65):
            with self.subTest(units=units[:2]), self.assertRaises(observer.ObservationError):
                observer.collect_services(units)

    def test_collector_failure_is_explicit_and_never_returns_empty_success(self):
        for error, code in ((subprocess.TimeoutExpired('systemctl', 10), 'systemctl_timeout'),
                            (process.OutputLimitExceeded(), 'systemctl_output_limit'),
                            (FileNotFoundError(), 'systemctl_unavailable')):
            with self.subTest(code=code), patch.object(observer.process, 'run', side_effect=error):
                with self.assertRaises(observer.ObservationError) as caught:
                    observer.collect_services(('example.service',))
                self.assertEqual(caught.exception.code, code)
        with patch.object(observer.process, 'run', return_value=subprocess.CompletedProcess(
                ['systemctl'], 1, b'', b'private diagnostic')) as run:
            with self.assertRaises(observer.ObservationError) as caught:
                observer.collect_services(('example.service',))
            self.assertEqual(caught.exception.code, 'systemctl_failed')
            self.assertNotIn('private diagnostic', str(caught.exception))
            self.assertEqual(run.call_args.kwargs['timeout'], 10)
            self.assertEqual(run.call_args.kwargs['output_limit'], observer.MAX_OUTPUT_BYTES)


if __name__ == '__main__':
    unittest.main()
