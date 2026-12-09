"""Fail before allocating disk space; never reclaim another task's files."""
import os
from pathlib import Path
import shutil

from .errors import Failure, OperationError
from .runtime_config import value
from .settings import DATA


def require_data_path(path):
    ancestor=Path(path).resolve()
    while not ancestor.exists():ancestor=ancestor.parent
    if value('STORAGE_REQUIRE_DATA_DISK') and ancestor.stat().st_dev == Path('/').stat().st_dev:
        raise RuntimeError('Project runtime paths must be on a data filesystem, not the system partition')


def require_data_disk():
    # Validate before mkdir, including a not-yet-created configured path.
    require_data_path(DATA)
    DATA.mkdir(parents=True, exist_ok=True)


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
