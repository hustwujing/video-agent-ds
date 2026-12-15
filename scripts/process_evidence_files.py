"""Private bounded evidence files and snapshots of the role logger's rotation chain.

The service writer owns the rotation protocol. Readers hold its existing gate
only while opening a bounded set of files, never while copying their contents.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import time

MAX_SEGMENTS = 31
LOCK_SECONDS = .05
MAX_RUN_RAW_BYTES = 256 * 1024**2
ERROR_CODES = frozenset({
    'evidence_source_not_regular', 'evidence_rotation_gate_missing',
    'evidence_rotation_gate_changed', 'evidence_rotation_gate_busy',
    'evidence_source_truncated_or_rewritten', 'evidence_rotation_not_locked',
    'evidence_rotation_not_regular', 'evidence_rotation_snapshot_timeout',
    'evidence_rotation_origin_evicted', 'evidence_rotation_duplicate_inode',
})


def error_code(error):
    """Retain a useful fixed reason without exposing arbitrary filesystem text."""
    if str(error) in ERROR_CODES:
        return str(error)
    if isinstance(error, FileNotFoundError):
        return 'evidence_source_or_rotation_segment_missing'
    if isinstance(error, PermissionError):
        return 'evidence_file_permission_denied'
    if isinstance(error, FileExistsError):
        return 'evidence_destination_already_exists'
    return 'evidence_file_io_failed'


def reserve_run_directory(path, units, output_bytes, service_logs):
    """Reserve bounded local disk before any suite may execute external work."""
    from shared.storage_budget import require_data_path, require_space
    path = Path(path).absolute()
    needed = units * (output_bytes + (4 * 1024**2 if service_logs else 0))
    if not 0 <= units <= 256 or not 0 <= needed <= MAX_RUN_RAW_BYTES:
        raise ValueError('Per-run raw evidence exceeds 256 MiB; split the selected suites')
    require_data_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    require_space(path.parent, needed)
    path.mkdir(mode=0o700, exist_ok=False)
    return path


def regular_open(path, flags=os.O_RDONLY):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError('evidence_source_not_regular')
        return fd
    except BaseException:
        os.close(fd)
        raise


def identity(info):
    return info.st_dev, info.st_ino


@contextmanager
def role_gate(path, expected=None):
    """An absent gate supports only the original non-rotating-file contract."""
    gate = Path(str(path) + '.lock')
    try:
        fd = regular_open(gate)
    except FileNotFoundError:
        if expected is not None:
            raise OSError('evidence_rotation_gate_missing')
        yield None
        return
    try:
        info = os.fstat(fd)
        if expected is not None and identity(info) != tuple(expected):
            raise OSError('evidence_rotation_gate_changed')
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError('evidence_rotation_gate_busy')
                time.sleep(.001)
        current = gate.lstat()
        if not stat.S_ISREG(current.st_mode) or identity(current) != identity(info):
            raise OSError('evidence_rotation_gate_changed')
        yield identity(info)
    finally:
        os.close(fd)


def open_start(path):
    with role_gate(path) as gate:
        fd = regular_open(path)
        try:
            info = os.fstat(fd)
            anchor = os.pread(fd, min(128, info.st_size), max(0, info.st_size - 128))
            return fd, info, hashlib.sha256(anchor).digest(), gate
        except BaseException:
            os.close(fd)
            raise


def rotation_snapshot(path, fd, start, anchor, gate):
    """Return pinned segments in exact writer order, or reject missing coverage.

    The caller owns the original descriptor; newly opened descriptors belong to
    the returned segments. Numeric names are trusted only under the same gate
    used at capture start by the known LockedRotatingFileHandler protocol.
    """
    opened = []
    try:
        with role_gate(path, gate) as current_gate:
            deadline = time.monotonic() + LOCK_SECONDS
            end = os.fstat(fd)
            prefix = os.pread(fd, min(128, start.st_size), max(0, start.st_size - 128))
            if end.st_size < start.st_size or hashlib.sha256(prefix).digest() != anchor:
                raise OSError('evidence_source_truncated_or_rewritten')
            current = Path(path).lstat()
            if not stat.S_ISREG(current.st_mode):
                raise OSError('evidence_source_not_regular')
            first = {'fd': fd, 'info': end, 'start': start.st_size, 'path': Path(path)}
            if identity(current) == identity(start):
                return [first]
            if gate is None or current_gate != gate:
                raise OSError('evidence_rotation_not_locked')
            found = None
            for number in range(1, MAX_SEGMENTS):
                candidate = Path(str(path) + '.' + str(number))
                info = candidate.lstat()  # A missing slot is a missing chain.
                if not stat.S_ISREG(info.st_mode):
                    raise OSError('evidence_rotation_not_regular')
                if identity(info) == identity(start):
                    found = number
                    first['path'] = candidate
                    break
                if time.monotonic() >= deadline:
                    raise OSError('evidence_rotation_snapshot_timeout')
            if found is None:
                raise OSError('evidence_rotation_origin_evicted')
            segments = [first]
            seen = {identity(start)}
            for number in range(found - 1, -1, -1):
                candidate = Path(str(path) + '.' + str(number)) if number else Path(path)
                extra = regular_open(candidate); opened.append(extra)
                info = os.fstat(extra)
                if identity(info) in seen:
                    raise OSError('evidence_rotation_duplicate_inode')
                seen.add(identity(info))
                segments.append({'fd': extra, 'info': info, 'start': 0, 'path': candidate})
                if time.monotonic() >= deadline:
                    raise OSError('evidence_rotation_snapshot_timeout')
            return segments
    except BaseException:
        for extra in opened:
            os.close(extra)
        raise


class RawEvidence:
    """Exact private prefix plus full-stream digest; never stop a paid child."""
    def __init__(self, path, limit):
        if type(limit) is not int or not 1 <= limit <= 4 * 1024**2:
            raise ValueError('Invalid raw evidence byte budget')
        self.path, self.limit = Path(path), limit
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise PermissionError('Raw evidence requires an owned private directory')
        self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        self.total = self.saved = 0
        self.sha, self.saved_sha = hashlib.sha256(), hashlib.sha256()
        self.error = None
        self.closed = False
        self.stream_complete = True

    def _write(self, raw):
        offset = 0
        while offset < len(raw):
            count = os.write(self.fd, raw[offset:])
            if count <= 0:
                raise OSError('evidence_write_incomplete')
            self.saved_sha.update(raw[offset:offset + count])
            self.saved += count
            offset += count

    def feed(self, raw):
        self.total += len(raw); self.sha.update(raw)
        if self.closed or self.error:
            return
        try:
            self._write(raw[:max(0, self.limit - self.saved)])
        except OSError:
            self.error = 'raw_evidence_write_failed'

    def finish(self, *, stream_complete=True):
        self.stream_complete = self.stream_complete and stream_complete
        if not self.closed:
            try:
                os.fsync(self.fd)
            except OSError:
                self.error = 'raw_evidence_sync_failed'
            finally:
                os.close(self.fd); self.closed = True
        return {'path': str(self.path.absolute()), 'bytes': self.total, 'saved_bytes': self.saved,
                'byte_limit': self.limit, 'sha256': self.sha.hexdigest(),
                'saved_sha256': self.saved_sha.hexdigest(),
                'stream_complete': self.stream_complete,
                'complete': self.error is None and self.saved == self.total and self.stream_complete,
                'error_code': self.error or ('raw_evidence_limit' if self.saved != self.total else
                                            'raw_evidence_stream_incomplete' if not self.stream_complete else None)}
