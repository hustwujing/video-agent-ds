"""Private original-operation evidence for the three seeded director canaries.

This module does not submit, recover, cancel or delete any business operation.
An unresolved intent is evidence for manual reconciliation, never replay authority.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

from shared import db
from shared.settings import DATA
from shared.runtime_config import value as configured
from legacy_paid_budget import identity, sync_directory

MAX_OPERATIONS = 6
MAX_ARGUMENT_BYTES = 32 * 1024
MAX_JOURNAL_BYTES = 128 * 1024
OPERATIONS = {'create_fixture', 'prepare_workspace', 'handoff_seed', 'enqueue_user', 'submit_video_read'}
ID = re.compile(r'[0-9a-f]{32}')


class SeedJournal:
    def __init__(self, *, timeout=1800):
        if type(timeout) is not int or not 1 <= timeout <= 1800:
            raise ValueError('Seed case timeout must be 1..1800 seconds')
        self.deadline = time.monotonic() + timeout
        self.blocked = False
        uid, cid, tid, lease = (db.ident() for _ in range(4))
        self.original = identity({'uid': uid, 'cid': cid, 'tid': tid, 'lease': lease,
                                  'username': 'real-material-' + uid[:12]})
        parent = Path(DATA).resolve() / 'real-machine-results'
        parent.mkdir(parents=True, exist_ok=True)
        if parent.resolve() != parent:
            raise ValueError('Seed evidence parent must not be symlinked')
        self.directory = Path(tempfile.mkdtemp(prefix='director-seed-', dir=parent))
        self.path = self.directory / 'journal.json'
        self.state = {'version': 1, 'identity': self.original.copy(), 'timeout_seconds': timeout,
                      'operations': [], 'cleanup_complete': False,
                      'scope': 'original canary operations only; no automatic replay or generation approval',
                      'acceptance_config_snapshot': {key: configured(key) for key in (
                          'DSH_MODEL_REQUEST_LIMIT', 'DSH_PROXY_TOTAL_SECONDS', 'DSH_TOOL_TIMEOUT_SECONDS',
                          'VIDEO_REVIEW_TIMEOUT_SECONDS', 'SANDBOX_REQUEST_BUDGET', 'SANDBOX_TASK_SECONDS')}}
        self.save()
        sync_directory(parent)

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('Original seeded case deadline expired; retain original evidence')
        return left

    def save(self):
        try:
            raw = (json.dumps(self.state, ensure_ascii=False, sort_keys=True) + '\n').encode()
            if len(raw) > MAX_JOURNAL_BYTES:
                raise ValueError('Seed journal exceeds byte bound')
            pending = self.directory / 'pending.tmp'
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(raw); output.flush(); os.fsync(output.fileno())
            os.replace(pending, self.path)
            sync_directory(self.directory)
        except BaseException:
            self.blocked = True
            raise

    def verify(self, case):
        if identity({key: case.get(key) for key in self.original}) != self.original:
            raise ValueError('Original seed identity changed')

    def begin(self, operation, arguments):
        self.remaining()
        if self.blocked:
            raise RuntimeError('Original seed operation is unconfirmed; no new side effect or cleanup')
        if operation not in OPERATIONS or len(self.state['operations']) >= MAX_OPERATIONS:
            raise ValueError('Invalid or excessive original seed operation')
        if any(item['operation'] == operation for item in self.state['operations']):
            raise ValueError('Original seed operation cannot be submitted again')
        if not isinstance(arguments, dict):
            raise ValueError('Original seed arguments must be an object')
        raw = json.dumps(arguments, ensure_ascii=False, sort_keys=True).encode()
        if len(raw) > MAX_ARGUMENT_BYTES:
            raise ValueError('Original seed arguments exceed byte bound')
        record = {'operation': operation, 'ordinal': len(self.state['operations']) + 1,
                  'state': 'intent', 'arguments': json.loads(raw),
                  'arguments_sha256': hashlib.sha256(raw).hexdigest()}
        self.state['operations'].append(record)
        self.blocked = True
        self.save()
        return record

    def received(self, record, receipt):
        if (not self.blocked or not self.state['operations'] or record is not self.state['operations'][-1]
                or record['state'] != 'intent' or not isinstance(receipt, dict)):
            raise ValueError('Receipt does not match the single original seed operation')
        operation = record['operation']
        safe = {}
        if operation == 'create_fixture':
            self.verify(receipt)
            safe = self.original.copy()
        elif operation in {'enqueue_user', 'submit_video_read'}:
            key = 'turn_id' if operation == 'enqueue_user' else 'job_id'
            value = receipt.get(key)
            if not isinstance(value, str) or not ID.fullmatch(value):
                raise ValueError('Original seed receipt has no valid ' + key)
            safe = {key: value}
        elif operation == 'prepare_workspace':
            run_id = receipt.get('run_id')
            if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id):
                raise ValueError('Original workspace receipt has no valid run_id')
            safe = {'run_id': run_id}
        elif operation == 'handoff_seed':
            if receipt.get('tid') != self.original['tid'] or receipt.get('seed_released') is not True:
                raise ValueError('Original seed handoff receipt is unconfirmed')
            safe = {'tid': self.original['tid'], 'seed_released': True}
        record.update(state='received', receipt=safe)
        self.save()
        self.blocked = False

    def unknown(self, record, error):
        self.blocked = True
        record.update(state='unknown', error_type=type(error).__name__,
                      reason='original_seed_operation_unconfirmed_no_retry')
        try:
            self.save()
        except BaseException:
            pass  # An already persisted intent survives; never mask the original error.

    def perform(self, operation, arguments, action, receipt):
        record = self.begin(operation, arguments)
        try:
            result = action()
            self.received(record, receipt(result))
            return result
        except BaseException as error:
            self.unknown(record, error)
            raise

    def cleaned(self, complete):
        self.state['cleanup_complete'] = complete is True
        self.save()
