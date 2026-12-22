"""Disposable foreground MySQL 8.0 for C17. Never attach to an existing instance."""
from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import tempfile
import threading
import time

import pymysql


def package(raw):
    path = Path(raw)
    if not path.is_absolute() or path.parts[-3:] != ('usr', 'sbin', 'mysqld'):
        raise ValueError('Require an absolute unpacked MySQL server path')
    base = path.parents[1]
    if (base == Path('/usr') or path.resolve(strict=True) != path or not path.is_file()
            or not os.access(path, os.X_OK) or path.stat().st_mode & 0o022
            or not (base / 'share/mysql/english/errmsg.sys').is_file()
            or not (base / 'lib/x86_64-linux-gnu').is_dir()):
        raise ValueError('Invalid isolated MySQL installation')
    return path


def child_limits():
    # The runner owns the process group. In addition, never outlive the case
    # process if it exits before the Python cleanup handlers get to run.
    if threading.active_count() != 1:
        raise RuntimeError('Private MySQL requires a single-threaded runner')
    prctl = ctypes.CDLL(None).prctl
    parent = os.getpid()

    def apply():
        if prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:  # PR_SET_PDEATHSIG
            os._exit(125)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (512 << 20, 512 << 20))
    return apply


class PrivateMySQL:
    def __init__(self, path, root, fd, database):
        self.path = path
        self.base = path.parents[1]
        self.root = root
        self.data = root / 'data'
        self.pid_file = root / 'server.pid'
        # Keep the AF_UNIX name short even inside deeply nested worktrees.
        self.socket = f'/proc/{os.getpid()}/fd/{fd}/mysql.sock'
        if Path(self.socket).parent.resolve(strict=True) != root or any(root.iterdir()):
            raise ValueError('Require a fresh private directory')
        self.database = database
        self.proc = None
        self.uuid = None
        self.logs = []

    def argv(self, init):
        return [
            str(self.path), '--no-defaults', '--persisted-globals-load=OFF',
            '--skip-networking', '--mysqlx=OFF', '--skip-log-bin', '--skip-name-resolve',
            '--secure-file-priv=NULL', '--innodb-buffer-pool-size=64M',
            '--innodb-flush-log-at-trx-commit=1', '--max-connections=8',
            '--performance-schema=OFF', '--log-error-verbosity=2',
            f'--basedir={self.base}', f'--lc-messages-dir={self.base}/share/mysql',
            f'--datadir={self.data}', f'--tmpdir={self.root}', f'--pid-file={self.pid_file}',
            f'--socket={self.socket}', *(['--user=root'] if os.geteuid() == 0 else []),
            *(['--initialize-insecure'] if init else []),
        ]

    def environment(self):
        return dict(LANG='C', HOME=str(self.root), TMPDIR=str(self.root),
                    LD_LIBRARY_PATH=str(self.base / 'lib/x86_64-linux-gnu'))

    def _launch(self, init):
        if self.proc is not None or (init and self.data.exists()) or len(self.logs) >= 3:
            raise RuntimeError('Unexpected private instance lifecycle')
        if self.pid_file.exists() or os.path.lexists(self.socket):
            raise RuntimeError('Stale private MySQL endpoint')
        self.log = self.root / f'child-{len(self.logs)}.log'
        with self.log.open('xb') as stream:
            self.proc = subprocess.Popen(
                self.argv(init), cwd=self.root, env=self.environment(), preexec_fn=child_limits(),
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                close_fds=True, umask=0o077)

    def _finish(self, timeout):
        code = self.proc.wait(timeout=timeout)
        pid = self.proc.pid
        self.proc = None
        with self.log.open('rb') as log:
            raw = log.read(1_048_577)
        if not raw or len(raw) > 1_048_576:
            raise AssertionError('Missing or oversized MySQL child log')
        messages = re.findall(rb'\[(System|Note|Warning|ERROR|Fatal)\] \[(MY-\d+)\]', raw)
        codes = sorted({key.decode() for _, key in messages})
        if (code != 0 or not codes or (self.logs and 'MY-010910' not in codes)
                or re.search(rb'\[(ERROR|Fatal)\]|got signal|assertion failure', raw, re.I)
                or any(not re.search(rb'\[(System|Note|Warning)\] \[MY-\d+\]', line)
                       for line in raw.splitlines() if line.strip())):
            raise AssertionError(f'Private MySQL exit {code}, message IDs {codes[:32]}')
        self.logs.append(dict(pid=pid, exit_code=code, size=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                              message_ids=codes[:32], warnings=sum(level == b'Warning' for level, _ in messages)))

    def initialize(self):
        self._launch(True)
        self._finish(60)

    def connect(self, *, admin=False):
        return pymysql.connect(
            unix_socket=self.socket, user='root', password='', database=None if admin else self.database,
            charset='utf8mb4', connect_timeout=2, read_timeout=5, write_timeout=5, autocommit=admin,
            cursorclass=pymysql.cursors.DictCursor,
            init_command=None if admin else 'SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')

    def start(self):
        self._launch(False)
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                self._finish(1)
                raise RuntimeError('Private MySQL exited before startup')
            if self.pid_file.exists() and Path(self.socket).is_socket():
                if self.pid_file.read_text().strip() == str(self.proc.pid):
                    with self.log.open('rb') as log:
                        raw = log.read(1_048_577)
                    if len(raw) > 1_048_576:
                        raise AssertionError('Private MySQL startup log overflow')
                    if b'[MY-010931]' in raw:  # MySQL 8.0 ready for connections
                        break
            time.sleep(.05)
        else:
            raise TimeoutError('Private MySQL did not become ready')
        with self.connect(admin=True) as connection, connection.cursor() as cur:
            cur.execute("""SELECT @@server_uuid AS instance, @@version AS version, @@socket AS endpoint,
                           @@datadir AS directory, @@skip_networking AS isolated, @@pid_file AS pid_file""")
            info = cur.fetchone()
            if (not info['version'].startswith('8.0.') or info['isolated'] != 1
                    or Path(info['directory']).resolve(strict=True) != self.data
                    or not os.path.samefile(info['endpoint'], self.socket)
                    or not os.path.samefile(info['pid_file'], self.pid_file)
                    or not info['instance'] or self.uuid not in (None, info['instance'])):
                raise AssertionError('Private MySQL identity or isolation mismatch')
            if self.uuid is None:
                self.uuid = info['instance']
                self.version = info['version']
                cur.execute(f'CREATE DATABASE {self.database} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')

    def stop(self):
        if self.proc is None or self.proc.poll() is not None:
            raise AssertionError('Private MySQL already down')
        self.proc.terminate()
        self._finish(20)
        if os.path.lexists(self.socket) or self.pid_file.exists():
            raise AssertionError('Private MySQL did not remove its socket and PID file')

    def cleanup(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=5)
            self.proc = None


@contextmanager
def isolated(root, database):
    binary = package(os.environ['XIAOBAI_TEST_MYSQLD'])
    if not re.fullmatch('xiaobai_claim_check_credits_[0-9a-f]{16}', database):
        raise ValueError('Invalid scratch database name')
    parent = root / '.data' / 'tmp'
    for folder in (parent.parent, parent):
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.resolve(strict=True) != folder or not folder.is_dir():
            raise ValueError('Require worktree-local private test storage')
    with tempfile.TemporaryDirectory(dir=parent, prefix='c17-') as tmp:
        path = Path(tmp)
        if path.stat().st_uid != os.geteuid() or stat.S_IMODE(path.stat().st_mode) != 0o700:
            raise PermissionError('Private temporary directory required')
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            server = PrivateMySQL(binary, path, fd, database)
            try:
                yield server
            finally:
                server.cleanup()
        finally:
            os.close(fd)
