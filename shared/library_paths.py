"""Version pins shared across processes; SQL task references survive restarts."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
import uuid
from pathlib import Path

from .settings import DATA,ROOT
from .runtime_config import value

_pinned=ContextVar('material_revision_root',default=None)
_process_nonce=uuid.uuid4().hex[:12]


def cache_base():
    from .storage_budget import require_data_path
    root=Path(os.getenv('XIAOBAI_LIBRARY_CACHE_ROOT',str(DATA/'material-library'))).resolve()
    require_data_path(root)
    return root


def cache_root():return cache_base()/f'process-{os.getpid()}-{_process_nonce}'


def current():
    selected=_pinned.get()
    if selected:return selected
    if value('LIBRARY_SYNC_ENABLED'):
        path=cache_root()/'current'
        if not (path/'.release.json').is_file():raise RuntimeError('素材库首次同步尚未完成')
        return path.resolve()
    return ROOT/'templates'


def revision(root=None):
    path=(root or current())/'.release.json'
    return int(json.loads(path.read_text())['revision']) if path.is_file() else None


class Pin:
    def __init__(self,root,fd=None):self.root,self.fd=root,fd
    def close(self):
        if self.fd is not None:os.close(self.fd);self.fd=None
    def __del__(self):self.close()


def same_lease_file(root,fd):
    """A recreated directory must never inherit protection from an old FD."""
    try:named=(root/'.lease').stat()
    except (FileNotFoundError,NotADirectoryError):return False
    held=os.fstat(fd)
    return (held.st_dev,held.st_ino)==(named.st_dev,named.st_ino)


def borrow(version=None):
    if not value('LIBRARY_SYNC_ENABLED'):return Pin(ROOT/'templates')
    from .material_sync import ensure_revision
    for _ in range(3):
        root=ensure_revision(version) if version is not None else current()
        try:fd=os.open(root/'.lease',os.O_RDONLY)
        except FileNotFoundError:continue
        try:
            fcntl.flock(fd,fcntl.LOCK_SH)
            if same_lease_file(root,fd):
                handle=Pin(root,fd);fd=None
                return handle
        finally:
            if fd is not None:os.close(fd)
    raise RuntimeError('素材版本暂不可用，请稍后重试')


@contextmanager
def pinned(version=None):
    existing=_pinned.get()
    if existing and (version is None or revision(existing)==version):yield existing;return
    handle=borrow(version)
    token=_pinned.set(handle.root)
    try:yield handle.root
    finally:_pinned.reset(token);handle.close()


@contextmanager
def pinned_task(ref_type,task_id,cid):
    if not value('LIBRARY_SYNC_ENABLED'):
        with pinned() as root:yield root
        return
    from . import db
    with db.tx() as cur:
        from .materials import lock_state
        lock_state(cur)
        cur.execute('SELECT revision FROM material_task_refs WHERE ref_type=%s AND task_id=%s',(ref_type,task_id))
        ref=cur.fetchone()
        if ref:version=ref['revision']
        else:
            cur.execute('SELECT active_run,library_revision FROM conversations WHERE id=%s',(cid,));row=cur.fetchone()
            version=row['library_revision'] if row and row['active_run'] and row['library_revision'] else revision()
            cur.execute('INSERT IGNORE INTO material_task_refs(ref_type,task_id,revision) VALUES(%s,%s,%s)',(ref_type,task_id,version))
    with pinned(version) as root:yield root
