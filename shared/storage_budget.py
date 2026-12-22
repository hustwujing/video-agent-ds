"""Fail before allocating disk space; never reclaim another task's files."""
import os
from pathlib import Path
import shutil

from .errors import Failure, OperationError
from .runtime_config import value
from .settings import DATA


SHARED_FILESYSTEMS={
    '9p','ceph','ceph-fuse','cifs','fuse.glusterfs','fuse.sshfs','glusterfs',
    'lustre','nfs','nfs4','smb3','virtiofs',
}


def _unescape_mount(value):
    for encoded,plain in ((r'\040',' '),(r'\011','\t'),(r'\012','\n'),(r'\134','\\')):
        value=value.replace(encoded,plain)
    return value


def filesystem_type(path,mountinfo=None):
    """Return the longest matching Linux mount type for an existing ancestor."""
    candidate=Path(path).resolve()
    while not candidate.exists():candidate=candidate.parent
    text=Path('/proc/self/mountinfo').read_text() if mountinfo is None else mountinfo
    matches=[]
    for line in text.splitlines():
        if ' - ' not in line:continue
        left,right=line.split(' - ',1);fields=left.split();kind=right.split()[0]
        if len(fields)<5:continue
        mount=Path(_unescape_mount(fields[4]))
        if candidate==mount or candidate.is_relative_to(mount):matches.append((len(mount.parts),kind))
    return max(matches,default=(0,''))[1]


def require_data_path(path):
    ancestor=Path(path).resolve()
    while not ancestor.exists():ancestor=ancestor.parent
    if value('STORAGE_REQUIRE_DATA_DISK') and ancestor.stat().st_dev == Path('/').stat().st_dev:
        raise RuntimeError('Project runtime paths must be on a data filesystem, not the system partition')
    if value('STORAGE_REQUIRE_DATA_DISK') and filesystem_type(ancestor) in SHARED_FILESYSTEMS:
        raise RuntimeError('Project runtime paths must use node-local storage, not a shared filesystem')


def require_data_disk():
    # Validate before mkdir, including a not-yet-created configured path.
    require_data_path(DATA)
    DATA.mkdir(parents=True, exist_ok=True)


BOSS_ORIGIN = 'http://shjd-boss.bilibili.co'
BOSS_PUBLIC = 'https://boss-shjd.biliapi.net'


def require_shared_object_store():
    """Every online data path uses the managed BOSS service and explicit credentials."""
    import re
    env = os.environ
    if not env.get('XIAOBAI_BOS_BUCKET'):
        raise RuntimeError('Distributed services require XIAOBAI_BOS_BUCKET')
    if (env.get('XIAOBAI_BOS_ENDPOINT', '').rstrip('/') != BOSS_ORIGIN
            or env.get('XIAOBAI_BOS_PUBLIC_ENDPOINT', BOSS_PUBLIC).rstrip('/') != BOSS_PUBLIC
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,62}', env['XIAOBAI_BOS_BUCKET'])
            or not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', env.get('XIAOBAI_BOS_PREFIX', ''))
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', env.get('XIAOBAI_BOS_REGION', ''))
            or not all(env.get('XIAOBAI_BOS_'+key, '').strip() for key in ('ACCESS_KEY_ID','SECRET_ACCESS_KEY'))
            or any(key.startswith(('XIAOBAI_S3_', 'AWS_ENDPOINT_URL')) for key in env)):
        raise RuntimeError('Managed BOSS configuration required')


def require_space(path, needed=0):
    free = shutil.disk_usage(path).free
    if free < needed + value('STORAGE_MIN_FREE_BYTES'):
        raise OperationError(Failure('storage_capacity', '存储空间暂时不足，本次操作尚未完成',
                                     'infrastructure', '请稍后重试；已有任务和素材会保留', True))


def tree_bytes(root):
    """Count hard-linked files once; do not follow the current symlink."""
    total = 0
    seen = set()
    for directory, _, names in os.walk(root, followlinks=False):
        for name in names:
            path = Path(directory)/name
            if path.is_symlink(): continue
            try: stat = path.stat()
            except FileNotFoundError: continue
            key = (stat.st_dev, stat.st_ino)
            if key not in seen:
                seen.add(key)
                total += stat.st_size
    return total
