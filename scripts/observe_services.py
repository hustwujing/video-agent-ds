"""Read-only, bounded systemd snapshots and observed service transitions.

NRestarts counts automatic restarts. Activation identities detect explicit
restarts too; sampled transitions are not a complete restart count or cause.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared import process
from shared.error_diagnostics import exception_details

MAX_UNITS = 64
MAX_OUTPUT_BYTES = 256 * 1024
MAX_PREVIOUS_BYTES = 4 * 1024 * 1024
PROPERTIES = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID',
              'InvocationID', 'ExecMainStartTimestamp',
              'ExecMainStartTimestampMonotonic', 'NRestarts', 'Result',
              'MemoryCurrent', 'TasksCurrent', 'CPUUsageNSec')
REQUIRED = ('Id', 'ActiveState', 'SubState', 'MainPID', 'NRestarts')
IDENTITY = ('ActiveState', 'SubState', 'MainPID', 'InvocationID',
            'ExecMainStartTimestamp', 'ExecMainStartTimestampMonotonic',
            'NRestarts', 'Result', 'LoadState')


class ObservationError(RuntimeError):
    def __init__(self, code, *, exit_code=None):
        self.code = code
        self.exit_code = exit_code
        super().__init__(code)


def _units(units):
    if not isinstance(units, (tuple, list)) or not 1 <= len(units) <= MAX_UNITS:
        raise ObservationError('invalid_service_bounds')
    if any(not isinstance(unit, str) or len(unit) > 192 or
           not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service', unit)
           for unit in units) or len(set(units)) != len(units):
        raise ObservationError('invalid_service_units')
    return tuple(units)


def _index(rows, units):
    if not isinstance(rows, list) or len(rows) > MAX_UNITS:
        raise ObservationError('invalid_service_snapshot')
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or any(key not in row for key in REQUIRED):
            raise ObservationError('incomplete_service_snapshot')
        item = {key: row[key] for key in PROPERTIES if key in row}
        if any(not isinstance(value, str) or len(value) > 1024 for value in item.values()):
            raise ObservationError('invalid_service_property')
        unit = item['Id']
        if unit not in units or unit in indexed:
            raise ObservationError('unexpected_or_duplicate_service')
        for key in ('MainPID', 'NRestarts'):
            if not re.fullmatch(r'[0-9]{1,20}', item[key]):
                raise ObservationError('invalid_service_counter')
        indexed[unit] = item
    return indexed


def parse_services(raw, units):
    units = _units(units)
    if len(raw.encode('utf-8')) > MAX_OUTPUT_BYTES:
        raise ObservationError('systemctl_output_limit')
    rows = []
    for block in raw.strip().split('\n\n'):
        if not block:
            continue
        row = {}
        for line in block.splitlines():
            key, separator, value = line.partition('=')
            if not separator or key not in PROPERTIES or key in row:
                raise ObservationError('invalid_systemctl_output')
            row[key] = value
        rows.append(row)
    indexed = _index(rows, units)
    if any('LoadState' not in row for row in indexed.values()):
        raise ObservationError('incomplete_service_snapshot')
    return [indexed[unit] for unit in units if unit in indexed]


def collect_services(units):
    units = _units(units)
    command = ['systemctl', 'show', *units,
               '--property=' + ','.join(PROPERTIES), '--no-pager']
    try:
        result = process.run(command, timeout=10, on_stderr=lambda line: None,
                             output_limit=MAX_OUTPUT_BYTES)
    except subprocess.TimeoutExpired as error:
        raise ObservationError('systemctl_timeout') from error
    except process.OutputLimitExceeded as error:
        raise ObservationError('systemctl_output_limit') from error
    except OSError as error:
        raise ObservationError('systemctl_unavailable') from error
    if result.returncode:
        raise ObservationError('systemctl_failed', exit_code=result.returncode)
    return parse_services(result.stdout.decode('utf-8', errors='replace'), units)


def collect_inventory(units):
    """Discover extra instances of expected roles; never start/stop any unit."""
    units = _units(units)
    roles = sorted({unit.removesuffix('.service').split('@', 1)[0] for unit in units})
    patterns = [pattern for role in roles for pattern in (role + '.service', role + '@*.service')]
    command = ['systemctl', 'list-units', '--type=service',
               '--state=active,activating,reloading,deactivating', '--plain', '--no-legend', '--no-pager', *patterns]
    try:
        result = process.run(command, timeout=10, output_limit=MAX_OUTPUT_BYTES, on_stderr=lambda _: None)
    except subprocess.TimeoutExpired as error:
        raise ObservationError('service_inventory_timeout') from error
    except process.OutputLimitExceeded as error:
        raise ObservationError('service_inventory_output_limit') from error
    except OSError as error:
        raise ObservationError('service_inventory_unavailable') from error
    if result.returncode:
        raise ObservationError('service_inventory_failed', exit_code=result.returncode)
    lines = result.stdout.decode('utf-8', errors='strict').splitlines()
    if len(lines) > MAX_UNITS:
        raise ObservationError('service_inventory_unit_limit')
    found = [line.split()[0] for line in lines if line.strip()]
    if found:
        _units(found)
    if any(unit.removesuffix('.service').split('@', 1)[0] not in roles for unit in found):
        raise ObservationError('service_inventory_unexpected_role')
    return {'expected_units': list(units), 'observed_active_units': sorted(found),
            'unexpected_units': sorted(set(found) - set(units)),
            'missing_active_units': sorted(set(units) - set(found))}


def compare_services(current, previous, units):
    units = _units(units)
    now, before = _index(current, units), _index(previous, units)
    missing = [unit for unit in units if unit not in now]
    report = {'baseline_units': [], 'missing_units': missing,
              'unhealthy_units': list(missing), 'transitions': [],
              'automatic_restart_counts': {unit: int(row['NRestarts'])
                  for unit, row in now.items() if int(row['NRestarts'])}}
    for unit, row in now.items():
        if (row.get('LoadState', 'loaded') != 'loaded' or row['ActiveState'] != 'active'
                or row['SubState'] != 'running' or int(row['MainPID']) <= 0):
            report['unhealthy_units'].append(unit)
        old = before.get(unit)
        if old is None:
            report['baseline_units'].append(unit)
            continue
        signals = []
        old_pid, new_pid = int(old['MainPID']), int(row['MainPID'])
        if old_pid and not new_pid:
            signals.append('process_stopped')
        elif new_pid and not old_pid:
            signals.append('process_started')
        elif old.get('InvocationID') and row.get('InvocationID') and old['InvocationID'] != row['InvocationID']:
            signals.append('activation_changed')
        elif (old.get('ExecMainStartTimestampMonotonic', '0').isdigit()
              and row.get('ExecMainStartTimestampMonotonic', '0').isdigit()
              and int(old.get('ExecMainStartTimestampMonotonic', '0')) > 0
              and int(row.get('ExecMainStartTimestampMonotonic', '0')) > 0
              and old['ExecMainStartTimestampMonotonic'] != row['ExecMainStartTimestampMonotonic']):
            signals.append('process_start_changed')
        elif old_pid and new_pid and old_pid != new_pid:
            signals.append('process_changed')
        if any(old[key] != row[key] for key in ('ActiveState', 'SubState')):
            signals.append('state_changed')
        if any(key in old and key in row and old[key] != row[key] for key in ('LoadState', 'Result')):
            if 'state_changed' not in signals:
                signals.append('state_changed')
        if old['NRestarts'] != row['NRestarts']:
            signals.append('automatic_restart_counter_changed')
        if signals:
            report['transitions'].append({'unit': unit, 'signals': signals,
                'before': {key: old[key] for key in IDENTITY if key in old},
                'after': {key: row[key] for key in IDENTITY if key in row}})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', type=Path, help='Previous private JSON snapshot; read only, at most 4 MiB')
    args = parser.parse_args()
    from shared.maintenance import WRITER_UNITS
    try:
        previous = []
        if args.previous:
            with args.previous.open('rb') as stream:
                raw = stream.read(MAX_PREVIOUS_BYTES + 1)
            if len(raw) > MAX_PREVIOUS_BYTES:
                raise ObservationError('previous_snapshot_limit')
            previous = json.loads(raw)['services']
        services = collect_services(WRITER_UNITS)
        report = {'observed_at': datetime.now(timezone.utc).isoformat(),
                  'services': services,
                  'service_inventory': collect_inventory(WRITER_UNITS),
                  'service_observation': compare_services(services, previous, WRITER_UNITS)}
    except (OSError, ValueError, KeyError, TypeError, ObservationError) as error:
        code = error.code if isinstance(error, ObservationError) else 'invalid_previous_snapshot'
        print(json.dumps({'status': 'failed', 'code': code, 'phase': 'service_observation',
                          'exit_code': error.exit_code if isinstance(error, ObservationError) else None,
                          **exception_details(error)}))
        return 2
    print(json.dumps(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
