"""Close explicitly authorized historical non-direct unknown requests offline, retaining all evidence.

The private plan contains operation_id, authorization and at most 100 exact
{pk_id, sha256} entries. This is administrative closure, never a billing verdict.
No upstream API is called. All writers must be stopped before --apply.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from shared import db, maintenance

MAX_REQUESTS = 100


def fingerprint(row):
    normalized = dict(row)
    normalized['receipt'] = db.decode(normalized['receipt'])
    return hashlib.sha256(json.dumps(normalized, sort_keys=True, ensure_ascii=True,
                                     default=str, separators=(',', ':')).encode()).hexdigest()


def validate(plan):
    if not isinstance(plan, dict) or not re.fullmatch(r'[a-f0-9]{32}', str(plan.get('operation_id', ''))):
        raise ValueError('A unique operation_id is required')
    authorization = plan.get('authorization')
    if not isinstance(authorization, str) or not 1 <= len(authorization.strip()) <= 500:
        raise ValueError('Explicit authorization reference is required')
    requests = plan.get('requests')
    if not isinstance(requests, list) or not 1 <= len(requests) <= MAX_REQUESTS:
        raise ValueError('Plan must contain 1..100 exact requests')
    for item in requests:
        if (not isinstance(item, dict) or type(item.get('pk_id')) is not int or item['pk_id'] <= 0
                or not re.fullmatch(r'[a-f0-9]{64}', str(item.get('sha256', '')))):
            raise ValueError('Each request needs its primary key and original full-row SHA256')
    if len({item['pk_id'] for item in requests}) != len(requests):
        raise ValueError('Duplicate primary key')
    return {item['pk_id']: item['sha256'] for item in requests}


def apply(plan):
    maintenance.require_offline()
    expected = validate(plan)
    with db.tx() as cur:
        cur.execute('SET SESSION innodb_lock_wait_timeout=5')
        cur.execute('SET SESSION MAX_EXECUTION_TIME=3000')
        cur.execute('SELECT * FROM provider_attempts WHERE pk_id IN %s ORDER BY pk_id LIMIT 101 FOR UPDATE',
                    (tuple(sorted(expected)),))
        rows = cur.fetchall()
        if len(rows) != len(expected):
            raise RuntimeError('Original request missing; nothing may be closed')
        jobs = tuple(sorted({row['job_id'] for row in rows}))
        cur.execute('SELECT id,status,phase,lease FROM media_jobs WHERE id IN %s LIMIT 101 FOR UPDATE', (jobs,))
        parents = cur.fetchall()
        if (len(parents) != len(jobs) or any(row['status'] not in {'completed', 'failed', 'cancelled'}
                                           or row['phase'] == 'cleanup' or row['lease'] is not None for row in parents)):
            raise RuntimeError('Every original parent must be terminal and unleased')
        changes = []
        already_closed = 0
        for row in rows:
            receipt = db.decode(row['receipt'])
            if receipt is None:
                receipt = {}
            if type(receipt) is not dict or 'direct' in receipt:
                raise RuntimeError('Administrative closure requires a historical non-direct request')
            audit = receipt.get('administrative_closure', {})
            if (row['state'] == 'closed_unknown' and audit.get('operation_id') == plan['operation_id']
                    and audit.get('original_sha256') == expected[row['pk_id']]
                    and audit.get('authorization') == plan['authorization']):
                already_closed += 1
                continue
            if (row['state'] != 'unknown' or row['task_id'] is not None
                    or fingerprint(row) != expected[row['pk_id']] or audit):
                raise RuntimeError('Original request changed or is not an eligible unknown request')
            changes.append((db.encode({'operation_id': plan['operation_id'],
                                      'authorization': plan['authorization'],
                                      'original_sha256': expected[row['pk_id']],
                                      'original_state': row['state'], 'side_effect_state': 'unknown',
                                      'closed_at': datetime.now(timezone.utc).isoformat()}), row['pk_id']))
        if changes:
            cur.executemany("UPDATE provider_attempts SET state='closed_unknown',"
                            "receipt=JSON_SET(COALESCE(receipt,JSON_OBJECT()),'$.administrative_closure',CAST(%s AS JSON)) "
                            "WHERE pk_id=%s AND state='unknown' AND task_id IS NULL", changes)
            if cur.rowcount != len(changes):
                raise RuntimeError('Closure compare-and-set failed; transaction rolled back')
        maintenance.require_offline()
    return {'closed': len(changes), 'already_closed': already_closed, 'operation_id': plan['operation_id']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--backup-dir', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.plan.stat().st_size > 128 * 1024:
        raise SystemExit('Plan exceeds 128 KiB')
    plan = json.loads(args.plan.read_text())
    expected = validate(plan)
    if not args.apply:
        print(json.dumps({'mode': 'plan_validation_only', 'count': len(expected),
                          'operation_id': plan['operation_id']}))
        return
    if not args.backup_dir:
        parser.error('--apply requires --backup-dir')
    with maintenance.offline():
        snapshot = maintenance.snapshot(args.backup_dir)
        result = apply(plan)
        result['backup_sha256'] = snapshot['file_sha256']
        (args.backup_dir / 'closure-result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
