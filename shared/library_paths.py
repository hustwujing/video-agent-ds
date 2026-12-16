"""Exact material package views; no local full-library search index exists."""

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path,PurePosixPath
import shutil
import uuid

from .settings import DATA,ROOT
from .runtime_config import value
from .errors import Failure,OperationError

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


def package_aliases(view=None):
    """Map only packages linked into this pinned view to logical library names.

    Resolving a symlink is necessary for local I/O, but its process-cache path
    must not become the persistent identity of a material reference.
    """
    selected=Path(view) if view is not None else Path(current())
    if not value('LIBRARY_SYNC_ENABLED'):return {}
    aliases={};cache=cache_base()
    for directory,folders,files in os.walk(selected,followlinks=False):
        for name in (*folders,*files):
            link=Path(directory)/name
            if not link.is_symlink():continue
            target=link.resolve(strict=True)
            relative=target.relative_to(cache) if target.is_relative_to(cache) else None
            if (relative is None or len(relative.parts)!=4 or not target.is_dir()
                    or not re.fullmatch(r'process-\d{1,20}-[a-f0-9]{12}',relative.parts[0])
                    or relative.parts[1]!='packages' or not relative.parts[2].isdigit()
                    or not re.fullmatch(r'\d{1,20}-[a-f0-9]{64}',relative.parts[3])):
                raise PermissionError('Material view target is outside the process cache')
            key='/'.join(relative.parts[2:])
            logical=link.relative_to(selected).as_posix()
            if key in aliases and aliases[key]!=logical:
                raise ValueError('Material package has ambiguous logical paths')
            aliases[key]=logical
    return aliases


def resolve_material_file(path,*,view=None):
    """Resolve a logical material file inside this view's exact package grants."""
    key=PurePosixPath(path)
    if (key.is_absolute() or '..' in key.parts or key.as_posix()!=path
            or '\\' in path or any(ord(char)<32 for char in path)):
        raise ValueError('Material path must be relative to the pinned view')
    view=Path(current() if view is None else view).resolve();candidate=view.joinpath(*key.parts).resolve()
    if not candidate.is_file():raise FileNotFoundError('Material file missing')
    if candidate.is_relative_to(view):return candidate
    for logical in package_aliases(view).values():
        prefix=PurePosixPath(logical)
        if key.is_relative_to(prefix) and candidate.is_relative_to((view/logical).resolve()):return candidate
    raise ValueError('Material file is outside the pinned package grants')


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
    descriptor=db.decode(row['descriptor'])
    try:package,fd=lease_package(item_id,item_version)
    except Exception as error:
        if descriptor.get('kind')=='shared':
            raise OperationError(Failure('material_runtime_dependencies_unavailable','系统创作基础素材暂不可用',
                'material_access','使用排查编号检查 platform 与 shared_assets 的精确版本缓存')) from error
        raise
    try:
        group='blueprints' if descriptor['kind']=='blueprint' else 'characters' if descriptor['kind'] in {'character','squad'} else ''
        relative=Path(group)/descriptor['slug'];target=Path(root)/relative;target.parent.mkdir(parents=True,exist_ok=True)
        try:target.symlink_to(package)
        except FileExistsError:
            if not target.is_symlink() or target.resolve()!=package.resolve():
                raise OperationError(Failure('material_path_conflict','本次素材存在相同路径的不同版本或素材',
                    'material_access','核对素材标识与绑定版本，不能覆盖另一份已绑定素材')) from None
    except BaseException:
        os.close(fd);raise
    handles=_package_handles.get()
    if handles is not None:handles.append(fd)
    else:os.close(fd)
    return target


def attach_task_refs(root,ref_type,task_id):
    from . import db
    limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
    with db.tx() as cur:
        cur.execute('SELECT item_id,item_version FROM material_task_refs WHERE ref_type=%s AND task_id=%s AND active=1 AND is_deleted=0 ORDER BY id LIMIT %s',(ref_type,task_id,limit+1));rows=cur.fetchall()
    if len(rows)>limit:raise RuntimeError('Task material reference projection exceeds configured bound')
    for row in rows:attach_item(root,row['item_id'],row['item_version'])


def borrow_library_path(path,cid=None):
    from . import db,telemetry as obs
    from .material_cache import lease_package
    key=Path(path);parts=key.parts
    def missing(code,message,reason):
        obs.event('material.preview.unavailable',error_code=code,reason=reason,
                  conversation_id=cid,scope='conversation' if cid else 'catalog',
                  path_sha256=hashlib.sha256(str(path).encode()).hexdigest())
        raise OperationError(Failure(code,message,'material_access','刷新素材列表或核对当前对话使用的素材'))
    if key.is_absolute() or '..' in parts or len(parts)<2 or parts[0] not in {'blueprints','characters','shared_assets','platform'}:
        missing('material_not_found','素材路径无效或素材不存在','invalid_path')
    kinds={'blueprints':('blueprint',),'characters':('character','squad'),'shared_assets':('shared',),'platform':('shared',)}[parts[0]]
    slug=parts[1] if parts[0] in {'blueprints','characters'} else parts[0]
    relative=Path(*parts[2:]) if parts[0] in {'blueprints','characters'} else Path(*parts[1:])
    with db.tx() as cur:
        if cid:
            limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
            cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,limit+1));refs=cur.fetchall();matches=set()
            if len(refs)>limit:raise RuntimeError('Conversation material reference projection exceeds configured bound')
            for batch_start in range(0,len(refs),500):
                batch=refs[batch_start:batch_start+500]
                if not batch:continue
                marks=','.join(['(%s,%s)']*len(batch));args=[entry for row in batch for entry in (row['item_id'],row['item_version'])]
                cur.execute('SELECT item_id,item_version,descriptor FROM material_item_versions WHERE (item_id,item_version) IN ('+marks+') AND is_deleted=0',args)
                for row in cur.fetchall():
                    descriptor=db.decode(row['descriptor'])
                    if descriptor.get('slug')==slug and descriptor.get('kind') in kinds:matches.add((row['item_id'],row['item_version']))
                if len(matches)>1:break
            if len(matches)>1:raise OperationError(Failure('material_path_conflict','本次素材路径对应多份绑定素材','material_access','核对同名素材和绑定版本，不能自动选择其中一份'))
            selected=next(iter(matches),None)
        else:
            cur.execute('SELECT id,current_version FROM material_items WHERE slug=%s AND kind IN %s AND is_deleted=0 LIMIT 2',(slug,kinds));rows=cur.fetchall()
            if len(rows)>1:raise OperationError(Failure('material_path_conflict','素材路径对应多份同名素材','material_access','核对素材类型及标识，不能自动选择其中一份'))
            selected=(rows[0]['id'],rows[0]['current_version']) if rows else None
    if not selected:
        if cid:missing('material_reference_unbound','当前对话未绑定这份素材，无法读取其历史版本','no_bound_version')
        missing('material_not_found','素材不存在或已从素材目录移除','no_current_item')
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
        from .materials import pin_runtime_dependencies
        pin_runtime_dependencies(cur,cid)
        limit=value('CONVERSATION_MATERIAL_REF_LIMIT')
        cur.execute('SELECT item_id,item_version FROM conversation_material_refs WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,limit+1));refs=cur.fetchall()
    if len(refs)>limit:raise RuntimeError('Conversation material reference projection exceeds configured bound')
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
        from .materials import inherit_conversation,pin_runtime_dependencies
        if ref_type!='turn':pin_runtime_dependencies(cur,cid,ref_type,task_id)
        inherit_conversation(cur,cid,ref_type,task_id)
    root,handles=task_view(ref_type,task_id);token=_pinned.set(root);handle_token=_package_handles.set(handles)
    try:yield root
    finally:
        _package_handles.reset(handle_token);_pinned.reset(token)
        for fd in handles:os.close(fd)
        shutil.rmtree(root,ignore_errors=True)
