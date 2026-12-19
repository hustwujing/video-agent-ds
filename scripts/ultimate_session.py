"""Bind both capacity collectors to the same new files before child launch."""
import os
from pathlib import Path
import re
import secrets
import stat

from shared.storage_budget import require_data_path

COMMAND = 'tests/run_ultimate_100k.py'
SESSION = 'XIAOBAI_ULTIMATE_CAPTURE_ID'
NAMES = ('api-0.log', 'api-1.log', 'executor-0.log', 'executor-1.log', 'executor-2.log',
         'capacity-events.log')


def directory(env, identity):
    if not re.fullmatch('[0-9a-f]{12}', identity):
        raise ValueError('Invalid capacity session')
    root = Path(env.get('XIAOBAI_AUDIT_OUTPUT', Path(__file__).resolve().parents[1]/'.data/ultimate-arrival'))
    work = root.absolute()/identity
    require_data_path(work)
    if work.resolve() != work:
        raise ValueError('Capacity session must not follow links')
    return work


def prepare(env):
    work = directory(env, secrets.token_hex(6))
    work.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = [work/name for name in NAMES]
    for path in paths:
        path.touch(mode=0o600, exist_ok=False)
    return work, paths


def start(env):
    if SESSION not in env:
        work, paths = prepare(env)
    else:
        work = directory(env, env[SESSION])
        info = work.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Capacity session requires an owned private directory')
        paths = [work/name for name in NAMES]
        for path in paths:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size):
                raise ValueError('Capacity source must be private, empty and new')
    (work/'started').touch(mode=0o600, exist_ok=False)
    return work, paths
