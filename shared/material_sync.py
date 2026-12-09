"""Validate immutable library releases, atomically activate and collect unused mirrors."""
from contextlib import contextmanager
import fcntl
import errno
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import tempfile
from threading import Event,Thread
import uuid
import atexit

from . import db,materials,telemetry as obs
from .library_paths import cache_root,cache_base,revision,same_lease_file
from .objects import digest
from .runtime_config import value
from .settings import ROOT
from .storage_budget import require_space, tree_bytes


def build_index(root):
    spec=importlib.util.spec_from_file_location('material_catalog_builder',ROOT/'templates/scripts/build_catalog.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    result=module.build_catalog(root)
    (root/'catalog_index.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    return result


def validate_tree(root):
    # Data only: never import or execute code from uploaded packages.
    for folder in ('blueprints','characters'): (root/folder).mkdir(exist_ok=True)
    json_files=list(root.rglob('*.json'))
    if sum(path.stat().st_size for path in json_files)>value('LIBRARY_JSON_TOTAL_BYTES'):
        raise materials.MaterialError('完整素材库内 JSON 文件总量超过配置上限，保留当前版本')
    for path in json_files:
        if path.stat().st_size>value('LIBRARY_METADATA_BYTES') and path.name!='catalog_index.json':
            raise materials.MaterialError('JSON 文件超过大小上限：'+path.name)
        json.loads(path.read_text())
    result=build_index(root)
    # Both index identity and file references must agree before publication.
    seen=set()
    for name,id_key in (('blueprints','blueprint_id'),('characters_and_squads','pack_id')):
        for entry in result[name]:
            key=(name,entry[id_key])
            if key in seen:raise materials.MaterialError('素材标识重复')
            seen.add(key)
            path=root/entry['manifest_path']
            metadata=json.loads(path.read_text())
            materials.describe(path.parent)
    for entry in result['characters_and_squads']:
        for member in entry.get('member_pack_ids',[]):
            if ('characters_and_squads',member) not in seen:raise materials.MaterialError('小队引用了不存在的角色：'+member)
    policy=json.loads((root/'platform/model_adapter_policy.json').read_text())
    if not isinstance(policy,dict):raise materials.MaterialError('模型适配规则格式无效')
    return result


@contextmanager
def sync_lock(*,blocking=True):
    base=cache_root();base.mkdir(parents=True,exist_ok=True)
    if not (base/'.owner.json').exists():
        (base/'.owner.json').write_text(json.dumps({'pid':os.getpid(),'hostname':socket.gethostname(),'start':process_start(os.getpid())}))
    with (base/'.sync.lock').open('a') as handle:
        try:fcntl.flock(handle,fcntl.LOCK_EX|(0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:yield False;return
        yield True


def release_path(version):return cache_root()/'releases'/f'v{int(version):020d}'


def link_or_copy(source,target):
    try:os.link(source,target)
    except OSError as error:
        if error.errno!=errno.EXDEV:raise
        shutil.copyfile(source,target)


def materialize(version,rows, *, destination=None):
    destination=Path(destination) if destination is not None else release_path(version)
    if (destination/'.release.json').is_file():return destination
    if sum(row['size_bytes'] for row in rows)>value('LIBRARY_MAX_RELEASE_BYTES'):
        raise materials.MaterialError('完整素材库超过本机同步大小上限')
    releases=destination.parent;releases.mkdir(parents=True,exist_ok=True)
    if len(rows)>value('LIBRARY_MAX_ITEMS') or len(json.dumps(rows,ensure_ascii=False).encode())>value('LIBRARY_CATALOG_MAX_BYTES'):
        raise materials.MaterialError('素材库索引超过配置容量，保留当前版本')
    # Conservative peak: old immutable trees + complete new tree + one ZIP.
    needed=sum(row['size_bytes'] for row in rows)+max((row['package_ref'].get('size',0) for row in rows),default=0)
    if tree_bytes(cache_root())+needed>value('LIBRARY_CACHE_MAX_BYTES'):
        raise materials.MaterialError('本进程素材缓存空间达到上限；保留当前版本及任务引用的旧版本，请等待旧任务完成或联系管理员调整容量')
    if tree_bytes(cache_base())+needed>value('LIBRARY_TOTAL_CACHE_MAX_BYTES'):
        raise materials.MaterialError('本机素材缓存总量达到上限（包含仍被任务引用的旧进程缓存），本轮不构建新副本；请等待旧任务完成或联系管理员调整容量')
    require_space(releases,needed)
    with tempfile.TemporaryDirectory(prefix='.staging-',dir=releases) as temporary:
        stage=Path(temporary)/'library';stage.mkdir()
        current=(cache_root()/'current').resolve()
        if (current/'.release.json').is_file():
            local_alias=release_path(revision(current))
            if local_alias.is_dir():current=local_alias
        old_rows={}
        if (current/'.release.json').is_file():
            old_rows=json.loads((current/'.release.json').read_text()).get('packages',{})
        for item in rows:
            group='blueprints' if item['kind']=='blueprint' else 'characters' if item['kind'] in ('character','squad') else ''
            relative=Path(group)/item['slug'];target=stage/relative
            ref=item['package_ref'];key=item['kind']+'/'+item['slug']
            if old_rows.get(key)==ref['sha256'] and (current/relative).is_dir():
                shutil.copytree(current/relative,target,copy_function=link_or_copy)
            else:
                archive=Path(temporary)/'package.zip';materials.store().get(ref,archive)
                actual=digest(archive)
                if actual['sha256']!=ref['sha256'] or actual['size']!=ref['size']:raise materials.MaterialError('素材包校验值不一致')
                extracted=Path(temporary)/('item-'+item['id']);extracted.mkdir()
                materials.unpack(archive,extracted)
                source=extracted/'files'
                if not source.is_dir():raise materials.MaterialError('线上素材包缺少 files 目录')
                target.parent.mkdir(parents=True,exist_ok=True);source.rename(target)
                archive.unlink();shutil.rmtree(extracted)
            if item['kind']!='shared':
                # Replace rather than overwrite a possibly hard-linked old inode.
                path=target/'.manifest-new';path.write_text(json.dumps(item['metadata'],ensure_ascii=False,indent=2)+'\n')
                os.replace(path,target/'manifest.json')
        validate_tree(stage)
        (stage/'.lease').touch()
        (stage/'.release.json').write_text(json.dumps({'revision':version,'packages':{
            row['kind']+'/'+row['slug']:row['package_ref']['sha256'] for row in rows}},sort_keys=True))
        # Same filesystem rename publishes only a fully checked immutable tree.
        os.replace(stage,destination)
    return destination


def validate_candidate(descriptor):
    """Use the same full index validator before a new upload becomes visible."""
    with sync_lock():
        version,rows=materials.snapshot()
        replacement={**descriptor,'id':db.ident(),'revision':version+1}
        rows=[r for r in rows if not (r['kind']==descriptor['kind'] and (r['slug']==descriptor['slug'] or r['entity_id']==descriptor['entity_id']))]
        rows.append(replacement)
        with tempfile.TemporaryDirectory(prefix='.candidate-',dir=cache_root()) as temporary:
            try:materialize(version+1,rows,destination=Path(temporary)/'checked')
            except KeyError as error:raise materials.MaterialError('素材索引校验失败，缺少字段 '+str(error)+'。请参考对应示例包补全 manifest、时间轴和角色字段后重新上传') from None
        return version


def ensure_revision(version):
    destination=release_path(version)
    if (destination/'.release.json').is_file():return destination
    with sync_lock():
        _,rows=materials.snapshot(version)
        return materialize(version,rows)


def cleanup(current_version):
    with db.tx() as cur:references=materials.active_references(cur)
    removed=[]
    for path in (cache_root()/'releases').glob('v*'):
        try:version=revision(path)
        except (OSError,ValueError):continue
        if version==current_version or references.get(version,0):continue
        try:fd=os.open(path/'.lease',os.O_RDONLY)
        except FileNotFoundError:continue
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:continue
            # Serialize new task references against the final deletion decision.
            with db.tx() as cur:
                materials.lock_state(cur)
                if not same_lease_file(path,fd) or materials.has_active_reference(cur,version):continue
                shutil.rmtree(path);removed.append(version)
        finally:os.close(fd)
    return removed


def sync_once():
    with sync_lock(blocking=False) as acquired:
        if not acquired:return None
        for stale in (cache_root()/'releases').glob('.staging-*'):
            shutil.rmtree(stale)
        with db.tx() as cur:
            cur.execute('SELECT revision FROM material_state WHERE id=1');version=cur.fetchone()['revision']
        link_path=cache_root()/'current'
        if (link_path/'.release.json').is_file() and revision(link_path)==version:
            return {'revision':version,'removed':cleanup(version)}
        if (link_path/'.release.json').is_file():cleanup(revision(link_path))
        version,rows=materials.snapshot(version)
        destination=materialize(version,rows)
        link=cache_root()/('.current-'+uuid.uuid4().hex)
        link.symlink_to(destination)
        os.replace(link,cache_root()/'current')
        removed=cleanup(version)
        return {'revision':version,'removed':removed,'items':len(rows)}


class Synchronizer:
    def __init__(self):
        self.stop=Event();self.thread=Thread(target=self.run,name='material-library-sync',daemon=True)
        self.service=os.getenv('XIAOBAI_SERVICE','api')
        if self.service=='edit-worker' and os.getenv('XIAOBAI_MEDIA_WORKER_ROLE')=='generation':self.service='generation-worker'
        self.node=socket.gethostname()+':'+self.service+':'+str(os.getpid())+':'+hashlib.sha256(str(cache_root()).encode()).hexdigest()[:12]
    def start(self):
        if value('LIBRARY_SYNC_ENABLED'):
            cache_root().mkdir(parents=True,exist_ok=True)
            (cache_root()/'.owner.json').write_text(json.dumps({'pid':os.getpid(),'hostname':socket.gethostname(),'start':process_start(os.getpid())}))
            self.thread.start();atexit.register(self.close)
        return self
    def close(self):
        if self.stop.is_set():return
        self.stop.set()
        if self.thread.is_alive():self.thread.join(timeout=1)
        if value('LIBRARY_SYNC_ENABLED'):
            try:self.report('stopped')
            except Exception:pass
    def report(self,state,error=None):
        version=revision(cache_root()) if (cache_root()/'.release.json').is_file() else 0
        if (cache_root()/'current/.release.json').is_file():version=revision(cache_root()/'current')
        with db.tx() as cur:
            cur.execute('INSERT INTO material_sync_status(node,revision,service,pid,state,error,synced_at) VALUES(%s,%s,%s,%s,%s,%s,IF(%s,NOW(6),NULL)) '
                        'ON DUPLICATE KEY UPDATE revision=VALUES(revision),service=VALUES(service),pid=VALUES(pid),state=VALUES(state),error=VALUES(error),checked_at=NOW(6),synced_at=IF(%s,NOW(6),synced_at)',
                        (self.node,version,self.service,os.getpid(),state,error,state=='ready',state=='ready'))
    def run(self):
        while not self.stop.is_set():
            try:
                self.report('syncing')
                result=sync_once()
                if result:
                    with db.tx() as cur:
                        cur.execute('INSERT INTO material_sync_status(node,revision,synced_at,error) VALUES(%s,%s,NOW(6),NULL) '
                                    'ON DUPLICATE KEY UPDATE revision=VALUES(revision),checked_at=NOW(6),synced_at=NOW(6),error=NULL',(self.node,result['revision']))
                    obs.event('library.sync.ready',**result)
                self.report('stopped' if self.stop.is_set() else 'ready' if result else 'skipped')
                collect_abandoned()
            except Exception as error:
                obs.event('library.sync.failed',level=logging.WARNING,error_type=type(error).__name__)
                try:
                    with db.tx() as cur:
                        cur.execute('INSERT INTO material_sync_status(node,error) VALUES(%s,%s) ON DUPLICATE KEY UPDATE checked_at=NOW(6),error=VALUES(error)',
                                    (self.node,('同步未完成：'+(str(error) if isinstance(error,(materials.MaterialError,ValueError,KeyError)) else type(error).__name__))[:500]))
                except Exception:pass
                try:self.report('error',str(error)[:300] if isinstance(error,materials.MaterialError) else type(error).__name__)
                except Exception:pass
            self.stop.wait(value('LIBRARY_SYNC_SECONDS'))


def process_start(pid):
    try:return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
    except FileNotFoundError:return None


def collect_abandoned():
    """Only dead local processes, no persistent task references, and no readers."""
    for root in cache_base().glob('process-*'):
        if root==cache_root() or root.is_symlink():continue
        handles=[]
        try:
            owner=json.loads((root/'.owner.json').read_text())
            if owner['hostname']!=socket.gethostname():continue
            if process_start(owner['pid'])==owner['start']:continue
            lock=os.open(root/'.sync.lock',os.O_CREAT|os.O_RDWR,0o600);handles.append(lock)
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            versions=[]
            for directory in (root/'releases').glob('v*'):
                versions.append(revision(directory));fd=os.open(directory/'.lease',os.O_RDONLY);handles.append(fd);fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                if not same_lease_file(directory,fd):raise FileNotFoundError('Material lease was replaced')
            with db.tx() as cur:
                materials.lock_state(cur)
                if any(materials.has_active_reference(cur,v) for v in versions):continue
                shutil.rmtree(root)
        except (OSError,ValueError,KeyError):continue
        finally:
            for fd in handles:os.close(fd)
