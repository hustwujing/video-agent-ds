"""Bind the isolated all-library export and both collectors to one fresh session."""
import json
import os
from pathlib import Path
import re
import secrets
import stat

from shared.storage_budget import require_data_path

COMMAND = 'tests/run_real_material_exports.py'
SESSION = 'XIAOBAI_EXPORT_CAPTURE_ID'
ROOT = Path(__file__).resolve().parents[1] / '.data/export-acceptance'
ROLES = ('api', 'media', 'nginx', 'redis')


def isolated(unit):
    if unit['command'] != COMMAND:
        return False
    args = unit['args']
    if '--deployed-library' in args:
        return False
    if '--scope=all' in args or any(args[i:i+2] == ['--scope', 'all'] for i in range(len(args))):
        if any(arg.partition('=')[0] == '--process-log' for arg in args):
            raise ValueError('Isolated all-library export owns its service logs')
        return True
    return False


def directory(identity):
    if not re.fullmatch('[0-9a-f]{32}', identity):
        raise ValueError('Invalid export session')
    work = ROOT / identity
    require_data_path(work)
    if work.resolve() != work:
        raise ValueError('Export session must not follow links')
    return work


def prepare():
    work = directory(secrets.token_hex(16))
    work.mkdir(mode=0o700, parents=True, exist_ok=False)
    paths = [work / (role + '.log') for role in ROLES]
    for path in paths:
        path.touch(mode=0o600, exist_ok=False)
    return work, paths


def start(env):
    if SESSION not in env:
        work, paths = prepare()
    else:
        work = directory(env[SESSION])
        info = work.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Export session requires an owned private directory')
        paths = [work / (role + '.log') for role in ROLES]
        for path in paths:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size):
                raise ValueError('Export service logs must be private, empty and new')
    (work / 'started').touch(mode=0o600, exist_ok=False)
    return work, dict(zip(ROLES, paths, strict=True))


def completed(work):
    """Validate the final receipt written after service and SQL teardown."""
    try:
        if work != directory(work.name):
            return False
        for role in ROLES:
            info = (work / (role + '.log')).lstat()
            if not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_nlink != 1:
                return False
        descriptor = os.open(work / 'database.result.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size > 1024):
                return False
            receipt = json.loads(stream.read(1025))
        return (receipt['execution_id'] == work.name and receipt['account_removed'] is True
                and receipt['database_removed'] is True)
    except (OSError, KeyError, TypeError, ValueError):
        return False
