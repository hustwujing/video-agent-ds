"""Private byte evidence for the owned loopback CLI fixture, never a retry."""
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

STREAM_LIMIT = 256 * 1024


def save_cli_result(root, *, job_id, request_key, attempt, result=None, timeout=None):
    if (not re.fullmatch(r'[0-9a-f]{32}', job_id)
            or not re.fullmatch(r'[0-9a-f]{64}', request_key)
            or type(attempt) is not int or not 1 <= attempt <= 2
            or (result is None) == (timeout is None)):
        raise ValueError('Invalid owned CLI evidence identity')
    parent = Path(root) / 'provider-cli-evidence'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink() or parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o077:
        raise ValueError('CLI evidence directory must be private and owned')
    directory = parent / uuid.uuid4().hex
    directory.mkdir(mode=0o700)
    value = result if result is not None else timeout
    record = {'job_id': job_id, 'request_key': request_key, 'attempt': attempt,
              'exit_code': result.returncode if result is not None else None,
              'timed_out': timeout is not None, 'streams': {}}
    for name in ('stdout', 'stderr'):
        raw = getattr(value, name, None) or b''
        if not isinstance(raw, bytes):
            raise TypeError('CLI evidence requires original bytes')
        saved = raw[:STREAM_LIMIT]
        path = directory / (name + '.raw')
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(saved)
            stream.flush()
            os.fsync(stream.fileno())
        record['streams'][name] = {'path': str(path), 'bytes': len(raw),
            'saved_bytes': len(saved), 'sha256': hashlib.sha256(raw).hexdigest(),
            'saved_sha256': hashlib.sha256(saved).hexdigest(), 'complete': len(raw) <= STREAM_LIMIT}
    manifest = directory / 'receipt.json'
    fd = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(record, stream, ensure_ascii=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    for path in (directory, parent, Path(root)):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return {'receipt_path': str(manifest), 'receipt_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest(),
            'exit_code': record['exit_code'], 'timed_out': record['timed_out'],
            'complete': all(item['complete'] for item in record['streams'].values())}
