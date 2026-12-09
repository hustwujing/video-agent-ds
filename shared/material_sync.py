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

from . import db,materials,telemetry as obs
from .library_paths import cache_root,revision
from .objects import digest
from .runtime_config import value
from .settings import ROOT


def build_index(root):
    spec=importlib.util.spec_from_file_location('material_catalog_builder',ROOT/'templates/scripts/build_catalog.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    result=module.build_catalog(root)
    (root/'catalog_index.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    return result


def validate_tree(root):
    # Data only: never import or execute code from uploaded packages.
    for folder in ('blueprints','characters'): (root/folder).mkdir(exist_ok=True)
    for path in root.rglob('*.json'):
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


def materialize(version,rows):
    destination=release_path(version)
    if (destination/'.release.json').is_file():return destination
    if sum(row['size_bytes'] for row in rows)>value('LIBRARY_MAX_RELEASE_BYTES'):
        raise materials.MaterialError('完整素材库超过本机同步大小上限')
    releases=destination.parent;releases.mkdir(parents=True,exist_ok=True)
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
                if materials.active_references(cur).get(version,0):continue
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
        self.node=socket.gethostname()+':'+hashlib.sha256(str(cache_root()).encode()).hexdigest()[:16]
    def start(self):
        if value('LIBRARY_SYNC_ENABLED'):self.thread.start()
        return self
    def close(self):
        self.stop.set()
        if self.thread.is_alive():self.thread.join(timeout=1)
    def run(self):
        while not self.stop.is_set():
            try:
                result=sync_once()
                if result:
                    with db.tx() as cur:
                        cur.execute('INSERT INTO material_sync_status(node,revision,synced_at,error) VALUES(%s,%s,NOW(6),NULL) '
                                    'ON DUPLICATE KEY UPDATE revision=VALUES(revision),checked_at=NOW(6),synced_at=NOW(6),error=NULL',(self.node,result['revision']))
                    obs.event('library.sync.ready',**result)
            except Exception as error:
                obs.event('library.sync.failed',level=logging.WARNING,error_type=type(error).__name__)
                try:
                    with db.tx() as cur:
                        cur.execute('INSERT INTO material_sync_status(node,error) VALUES(%s,%s) ON DUPLICATE KEY UPDATE checked_at=NOW(6),error=VALUES(error)',
                                    (self.node,('同步未完成：'+(str(error) if isinstance(error,(materials.MaterialError,ValueError,KeyError)) else type(error).__name__))[:500]))
                except Exception:pass
            self.stop.wait(value('LIBRARY_SYNC_SECONDS'))
