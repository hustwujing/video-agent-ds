"""Exact material package views; no local full-library search index exists."""

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import shutil
import uuid

from .settings import DATA,ROOT
from .runtime_config import value

_pinned=ContextVar('material_view_root',default=None)
_package_handles=ContextVar('material_package_handles',default=None)
_process_nonce=uuid.uuid4().hex[:12]


def cache_base():
    from .storage_budget import require_data_path
    root=Path(os.getenv('XIAOBAI_LIBRARY_CACHE_ROOT',str(DATA/'material-library'))).resolve();require_data_path(root);return root


def cache_root():return cache_base()/f'process-{os.getpid()}-{_process_nonce}'


def current():
    selected=_pinned.get()
    if selected:return selected
    if value('LIBRARY_SYNC_ENABLED'):raise RuntimeError('当前操作尚未绑定精确素材版本')
    return ROOT/'templates'


def revision(root=None):
    selected=root or _pinned.get()
    marker=Path(selected)/'.release.json' if selected else None
    if marker and marker.is_file():return int(json.loads(marker.read_text())['revision'])
    if not value('LIBRARY_SYNC_ENABLED'):return None
    from .material_search import ready_state
    return int(ready_state(False).get('applied_revision') or 0)


class Pin:
    def __init__(self,root,fd=None):self.root,self.fd=Path(root),fd
    def close(self):
        if self.fd is not None:os.close(self.fd);self.fd=None
    def __del__(self):self.close()


def same_lease_file(root,fd):
    try:named=(Path(root)/'.lease').stat();held=os.fstat(fd)
    except (FileNotFoundError,NotADirectoryError):return False
    return (held.st_dev,held.st_ino)==(named.st_dev,named.st_ino)


def borrow(version=None):
    selected=_pinned.get()
    if selected and (version is None or revision(selected)==version):return Pin(selected)
    if value('LIBRARY_SYNC_ENABLED'):raise RuntimeError('集中素材库只能在对话或任务的精确版本视图中读取')
    return Pin(ROOT/'templates')


@contextmanager
def pinned(version=None):
    existing=_pinned.get()
    if existing and (version is None or revision(existing)==version):yield existing;return
    handle=borrow(version);token=_pinned.set(handle.root)
    try:yield handle.root
    finally:_pinned.reset(token);handle.close()


@contextmanager
def bound(root):
    """Bind an already pinned task view inside an MCP handler thread."""
    token=_pinned.set(Path(root))
    try:yield Path(root)
    finally:_pinned.reset(token)


def attach_item(root,item_id,item_version):
    from . import db
    from .material_cache import lease_package
    with db.tx() as cur:
        cur.execute('SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=%s AND is_deleted=0',(item_id,item_version));row=cur.fetchone()
    if not row:raise RuntimeError('素材版本元信息不存在')
    descriptor=db.decode(row['descriptor']);package,fd=lease_package(item_id,item_version)
    try:
        group='blueprints' if descriptor['kind']=='blueprint' else 'characters' if descriptor['kind'] in {'character','squad'} else ''
        relative=Path(group)/descriptor['slug'];target=Path(root)/relative;target.parent.mkdir(parents=True,exist_ok=True)
        if not target.exists():
            temporary=target.parent/('.link-'+uuid.uuid4().hex);temporary.symlink_to(package);os.replace(temporary,target)
    except BaseException:
        os.close(fd);raise
    handles=_package_handles.get()
    if handles is not None:handles.append(fd)
    else:os.close(fd)
    return target


def attach_task_refs(root,ref_type,task_id):
    from . import db
    with db.tx() as cur:
        cur.execute('SELECT item_id,item_version FROM material_task_refs WHERE ref_type=%s AND task_id=%s AND active=1 AND is_deleted=0 ORDER BY id',(ref_type,task_id));rows=cur.fetchall()
    for row in rows:attach_item(root,row['item_id'],row['item_version'])


def borrow_library_path(path,cid=None):
    from . import db
    from .material_cache import lease_package
    key=Path(path);parts=key.parts
    if len(parts)<2 or parts[0] not in {'blueprints','characters','shared_assets','platform'}:raise FileNotFoundError(path)
    slug=parts[1] if parts[0] in {'blueprints','characters'} else parts[0]
    relative=Path(*parts[2:]) if parts[0] in {'blueprints','characters'} else Path(*parts[1:])
    with db.tx() as cur:
        if cid:
            cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id',(cid,));refs=cur.fetchall();selected=None
            for batch_start in range(0,len(refs),500):
                batch=refs[batch_start:batch_start+500]
                if not batch:continue
                marks=','.join(['(%s,%s)']*len(batch));args=[entry for row in batch for entry in (row['item_id'],row['item_version'])]
                cur.execute('SELECT item_id,item_version,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0',args)
                for row in cur.fetchall():
                    if db.decode(row['descriptor']).get('slug')==slug:selected=(row['item_id'],row['item_version']);break
                if selected:break
        else:
            cur.execute('SELECT id,current_version FROM material_items WHERE slug=%s AND is_deleted=0',(slug,));row=cur.fetchone();selected=(row['id'],row['current_version']) if row else None
    if not selected:raise FileNotFoundError(path)
    package,fd=lease_package(*selected)
    return Pin(package,fd),relative


def _view_marker(candidate):
    from .material_search import ready_state
    state=ready_state(False);(candidate/'.release.json').write_text(json.dumps({'revision':state.get('applied_revision',0),'collection':state.get('active_collection')}))


def task_view(ref_type,task_id):
    root=cache_root()/'task-views'/(ref_type+'-'+task_id+'-'+uuid.uuid4().hex);candidate=root.parent/('.view-'+uuid.uuid4().hex);candidate.mkdir(parents=True,exist_ok=False);_view_marker(candidate)
    handles=[];token=_package_handles.set(handles)
    try:attach_task_refs(candidate,ref_type,task_id)
    except BaseException:
        for fd in handles:os.close(fd)
        shutil.rmtree(candidate,ignore_errors=True);raise
    finally:_package_handles.reset(token)
    root.parent.mkdir(parents=True,exist_ok=True)
    if root.exists():shutil.rmtree(root)
    os.replace(candidate,root);return root,handles


@contextmanager
def pinned_conversation(cid):
    from . import db
    root=cache_root()/'conversation-views'/(cid+'-'+uuid.uuid4().hex);candidate=root.parent/('.view-'+uuid.uuid4().hex);candidate.mkdir(parents=True);_view_marker(candidate)
    with db.tx() as cur:
        cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id',(cid,));refs=cur.fetchall()
    handles=[];handle_token=_package_handles.set(handles)
    try:
        for ref in refs:attach_item(candidate,ref['item_id'],ref['item_version'])
    except BaseException:
        for fd in handles:os.close(fd)
        shutil.rmtree(candidate,ignore_errors=True);raise
    finally:_package_handles.reset(handle_token)
    root.parent.mkdir(parents=True,exist_ok=True)
    if root.exists():shutil.rmtree(root)
    os.replace(candidate,root);token=_pinned.set(root);handle_token=_package_handles.set(handles)
    try:yield root
    finally:
        _package_handles.reset(handle_token);_pinned.reset(token)
        for fd in handles:os.close(fd)
        shutil.rmtree(root,ignore_errors=True)


@contextmanager
def pinned_task(ref_type,task_id,cid):
    if not value('LIBRARY_SYNC_ENABLED'):
        with pinned() as root:yield root
        return
    from . import db
    with db.tx() as cur:
        from .materials import inherit_conversation
        inherit_conversation(cur,cid,ref_type,task_id)
    root,handles=task_view(ref_type,task_id);token=_pinned.set(root);handle_token=_package_handles.set(handles)
    try:yield root
    finally:
        _package_handles.reset(handle_token);_pinned.reset(token)
        for fd in handles:os.close(fd)
        shutil.rmtree(root,ignore_errors=True)
