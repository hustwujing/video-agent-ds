"""Per-process package-cache readiness and central Milvus visibility checks."""

from contextlib import contextmanager
import atexit
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import socket
from threading import Event,Thread
import time
import uuid

from . import db,materials,material_search,telemetry as obs
from .library_paths import cache_root,cache_base
from .runtime_config import value


@contextmanager
def sync_lock(*,blocking=True):
    root=cache_root();root.mkdir(parents=True,exist_ok=True)
    with (root/'.sync.lock').open('a') as handle:
        try:fcntl.flock(handle,fcntl.LOCK_EX|(0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:yield False;return
        yield True


def validate_candidate(descriptor):
    """Validate one upload without rebuilding or downloading the entire library."""
    documents=materials.search_projection(descriptor)
    if len(documents)>value('LIBRARY_SEARCH_DOCS_PER_ITEM'):raise materials.MaterialError('单个素材产生的搜索条目过多，请拆分素材包')
    with db.tx() as cur:
        cur.execute("SELECT current_revision FROM material_release_state WHERE scope_key='global' AND is_deleted=0");revision=cur.fetchone()['current_revision']
        materials.validate_references(cur,descriptor)
        if documents:
            marks=','.join(['%s']*len(documents));cur.execute('SELECT doc_key,item_id FROM material_search_documents WHERE doc_key IN ('+marks+')',[row['doc_key'] for row in documents])
            # The transactional publisher repeats the ownership/item check under locks.
            matched=cur.fetchall()
            cur.execute('SELECT id FROM material_items WHERE kind=%s AND (slug=%s OR entity_id=%s)',(descriptor['kind'],descriptor['slug'],descriptor['entity_id']))
            own={row['id'] for row in cur.fetchall()}
            conflict=next((row['doc_key'] for row in matched if row['item_id'] not in own),None)
            if conflict:raise materials.MaterialError('素材搜索标识与已有素材冲突：'+conflict)
    return revision


def sync_once():
    with sync_lock(blocking=False) as acquired:
        if not acquired:return None
        state=material_search.ready_state()
        if not state['ready']:raise RuntimeError('Milvus 素材索引尚未追平 MySQL：'+str(state.get('error') or '等待 material-indexer'))
        if not material_search.health():raise RuntimeError('Milvus 素材检索服务不可用')
        return {'revision':state['applied_revision'],'collection':state['active_collection']}


class Synchronizer:
    def __init__(self):
        self.stop=Event();self.ready=Event();self.thread=Thread(target=self.run,name='material-library-sync',daemon=True);self.failure=None;self.next_cleanup=0
        self.service=os.getenv('XIAOBAI_SERVICE','api')
        if self.service=='edit-worker' and os.getenv('XIAOBAI_MEDIA_WORKER_ROLE')=='generation':self.service='generation-worker'
        self.node=f'{socket.gethostname()}:{self.service}:{os.getpid()}:{uuid.uuid4().hex[:12]}'

    def start(self):
        if not value('LIBRARY_SYNC_ENABLED'):self.ready.set();return self
        root=cache_root();root.mkdir(parents=True,exist_ok=True)
        (root/'.owner.json').write_text(json.dumps({'pid':os.getpid(),'hostname':socket.gethostname(),'start':process_start(os.getpid()),'node':self.node}))
        from .material_cache import configure_node,initialize
        configure_node(self.node,self.service,os.getpid());initialize();self.report('starting')
        self.thread.start();atexit.register(self.close)
        if not self.ready.wait(value('LIBRARY_STARTUP_SECONDS')):
            self.close();raise RuntimeError('Material search startup did not become ready: '+(self.failure or 'timeout'))
        return self

    def close(self):
        if self.stop.is_set():return
        self.stop.set()
        if self.thread.is_alive():self.thread.join(timeout=2)
        if value('LIBRARY_SYNC_ENABLED'):
            try:
                self.report('stopped')
                with db.tx() as cur:
                    cur.execute('UPDATE material_process_cache_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s AND is_deleted=0',(self.node,))
                    cur.execute('UPDATE material_sync_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s',(self.node,))
            except Exception:pass

    def report(self,state,error=None,revision=0):
        with db.tx() as cur:
            cur.execute('INSERT INTO material_sync_status(node,revision,service,pid,state,error,checked_at,synced_at) VALUES(%s,%s,%s,%s,%s,%s,NOW(6),IF(%s,NOW(6),NULL)) '
                        'ON DUPLICATE KEY UPDATE revision=VALUES(revision),service=VALUES(service),pid=VALUES(pid),state=VALUES(state),error=VALUES(error),checked_at=NOW(6),'
                        'synced_at=IF(%s,NOW(6),synced_at),is_deleted=0,mtime=NOW(6)',
                        (self.node,revision,self.service,os.getpid(),state,error,state=='ready',state=='ready'))

    def run(self):
        while not self.stop.is_set():
            failed=False
            try:
                result=sync_once()
                if result:
                    self.report('ready',revision=result['revision']);self.ready.set();self.failure=None
                    obs.event('library.sync.ready',**result)
                else:self.report('skipped')
                collect_abandoned()
                if time.time()>=self.next_cleanup:
                    from .material_cache import cleanup
                    cleanup();self.next_cleanup=time.time()+value('LIBRARY_CACHE_CLEANUP_SECONDS')
            except Exception as error:
                failed=True;self.failure=str(error)[:300]
                obs.event('library.sync.failed',level=logging.WARNING,error_type=type(error).__name__)
                try:self.report('error',self.failure)
                except Exception:pass
            if failed and not self.ready.is_set():self.stop.wait(min(1,value('LIBRARY_SYNC_SECONDS')))
            else:self.stop.wait(value('LIBRARY_SYNC_SECONDS'))


def process_start(pid):
    try:return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
    except FileNotFoundError:return None


def _referenced_packages(root):
    refs=[]
    for marker in (root/'packages').glob('*/*/.package.json'):
        try:
            data=json.loads(marker.read_text());refs.append((int(data['item_id']),int(data['item_version']),marker.parent))
        except (OSError,ValueError,KeyError):return None
    return refs


def collect_abandoned():
    """Collect only dead process caches with no active task reference or reader."""
    for root in cache_base().glob('process-*'):
        if root==cache_root() or root.is_symlink():continue
        handles=[]
        try:
            owner=json.loads((root/'.owner.json').read_text())
            if owner['hostname']!=socket.gethostname() or process_start(owner['pid'])==owner['start']:continue
            lock=os.open(root/'.sync.lock',os.O_CREAT|os.O_RDWR,0o600);handles.append(lock);fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            packages=_referenced_packages(root)
            if packages is None:continue
            for item_id,item_version,path in packages:
                with db.tx() as cur:
                    if materials.has_active_reference(cur,item_id,item_version):raise BlockingIOError()
                lease=os.open(path/'.lease',os.O_RDONLY);handles.append(lease);fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
            trash=cache_base()/('.abandoned-'+uuid.uuid4().hex);os.replace(root,trash);shutil.rmtree(trash)
            if owner.get('node'):
                with db.tx() as cur:
                    cur.execute('UPDATE material_process_cache_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s AND is_deleted=0',(owner['node'],))
                    cur.execute('UPDATE material_sync_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s',(owner['node'],))
        except (OSError,ValueError,KeyError,BlockingIOError):continue
        finally:
            for fd in handles:os.close(fd)
