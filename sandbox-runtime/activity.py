"""Bounded cross-process execution notices; never include code or arguments."""
import fcntl
import json
import os
import re
from pathlib import Path
import time
import uuid

SESSION_ID = uuid.uuid4().hex
MAX_BYTES = 2 * 1024**2


def mark_gap(path):
    try:
        Path(str(path) + '.gap').touch(exist_ok=True)
    except OSError:
        pass


def notice(identity, kind, status, **fields):
    path = os.getenv('XIAOBAI_TASK_ACTIVITY')
    if not path:return
    value = {'id':identity,'kind':kind,'status':status,'observed_ms':int(time.time()*1000),**fields}
    raw = (json.dumps(value, separators=(',', ':'))+'\n').encode()
    if len(raw) > 2048:
        mark_gap(path)
        return
    try:
        limit = min(16 * 1024**2, max(65536, int(os.getenv('XIAOBAI_TASK_ACTIVITY_BYTES', str(MAX_BYTES)))))
        with Path(path).open('a+b') as sink:
            fcntl.flock(sink.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            sink.seek(0, 2)
            size = sink.tell()
            if size + len(raw) <= limit - 256:
                sink.write(raw)
            elif size <= limit - 256:
                sink.write(b'{"audit_gap":true}\n')
                # Fixed padding ends further writes; no unbounded lost-event log.
                sink.write(b' ' * (limit - sink.tell()))
            sink.flush()
    except (OSError, ValueError):
        mark_gap(path)  # Missing evidence must not restart an accepted user operation.


def begin(kind='execute', *, operation=None, request_id=None):
    native = str(request_id) if request_id is not None else uuid.uuid4().hex
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,63}', native):
        notice('invalid_call_identity',kind,'finished',audit_gap=True)
        return 'invalid_call_identity'
    identity = SESSION_ID + '.' + native
    notice(identity,kind,'started',operation=operation,native_call_id=native,outcome='started')
    return identity


def finish(identity,kind='execute', *, operation=None, outcome='unknown', exit_code=None, failure=None):
    detail = {}
    if failure and outcome == 'failed':
        from sandbox_issues import safe_failure
        detail = safe_failure(failure)
    notice(identity,kind,'finished',operation=operation,outcome=outcome,
           **({'script_failure':detail} if detail else {}),
           **({'exit_code':exit_code} if type(exit_code) is int else {}))
