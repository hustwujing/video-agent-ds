"""Per-process package-cache readiness and central Milvus visibility checks."""

from contextlib import contextmanager
import atexit
import fcntl
import json
from itertools import islice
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
from .sync_diagnostics import SyncFailure, record as record_failure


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
            cur.execute('(SELECT id FROM material_items FORCE INDEX(uk_material_slug) WHERE kind=%s AND slug=%s) '
                        'UNION ALL (SELECT id FROM material_items FORCE INDEX(uk_material_entity) WHERE kind=%s AND entity_id=%s)',
                        (descriptor['kind'],descriptor['slug'],descriptor['kind'],descriptor['entity_id']))
            own={row['id'] for row in cur.fetchall()}
            conflict=next((row['doc_key'] for row in matched if row['item_id'] not in own),None)
            if conflict:raise materials.MaterialError('素材搜索标识与已有素材冲突：'+conflict)
    return revision


def sync_once():
    with sync_lock(blocking=False) as acquired:
        if not acquired:return None
        try:state=material_search.ready_state()
        except Exception as error:
            raise SyncFailure('material_index_state_unavailable','index_readiness','素材索引状态读取失败') from error
        if not state['ready']:
            catching_up = state.get('state') == 'building' or (
                state.get('state') == 'ready' and state.get('active_collection')
                and state['current_revision'] > state['applied_revision'])
            if catching_up and not state.get('error'):
                return {'pending':True,'revision':state['applied_revision'],
                        'target_revision':state['current_revision']}
            raise SyncFailure('material_index_not_ready','index_readiness',
                'Milvus 素材索引尚未追平 MySQL：'+str(state.get('error') or '等待 material-indexer'),
                current_revision=state.get('current_revision'),applied_revision=state.get('applied_revision'))
        try:
            if not material_search.health(raise_errors=True):raise RuntimeError('Milvus health returned false')
        except Exception as error:
            raise SyncFailure('material_search_unavailable','search_health','Milvus 素材检索服务不可用') from error
        return {'revision':state['applied_revision'],'collection':state['active_collection']}


class Synchronizer:
    def __init__(self):
        self.stop=Event();self.ready=Event();self.thread=Thread(target=self.run,name='material-library-sync',daemon=True);self.failure=None;self.next_cleanup=0
        self.service=os.getenv('XIAOBAI_SERVICE','api')
        self.node=uuid.uuid4().hex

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
                retire_cache_status(self.node)
                with db.tx() as cur:
                    cur.execute('UPDATE material_sync_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s',(self.node,))
            except Exception:pass

    def report(self,state,error=None,revision=0):
        with db.tx() as cur:
            cur.execute('INSERT INTO material_sync_status(node,revision,service,pid,state,error,checked_at,synced_at) VALUES(%s,%s,%s,%s,%s,%s,NOW(6),IF(%s,NOW(6),NULL)) '
                        'ON DUPLICATE KEY UPDATE revision=VALUES(revision),service=VALUES(service),pid=VALUES(pid),state=VALUES(state),error=VALUES(error),checked_at=NOW(6),'
                        'synced_at=IF(%s,NOW(6),synced_at),is_deleted=0,mtime=NOW(6)',
                        (self.node,revision,self.service,os.getpid(),state,error,state=='ready',state=='ready'))

    def run(self):
        previous_failure = None
        while not self.stop.is_set():
            failed=False
            result=None
            phase='sync_lock'
            try:
                result=sync_once()
                phase='status_report'
                if result and result.get('pending'):
                    self.report('pending',revision=result['revision'])
                    self.failure='素材索引正在同步：'+str(result['revision'])+'/'+str(result['target_revision'])
                    obs.event('library.sync.pending',**result)
                elif result:
                    self.report('ready',revision=result['revision']);self.ready.set();self.failure=None
                    obs.event('library.sync.ready',**result)
                else:self.report('skipped')
                phase='abandoned_cache_cleanup'
                collect_abandoned()
                if time.time()>=self.next_cleanup:
                    from .material_cache import cleanup
                    phase='cache_cleanup'
                    cleanup();self.next_cleanup=time.time()+value('LIBRARY_CACHE_CLEANUP_SECONDS')
                if result and not result.get('pending') and previous_failure:
                    obs.event('library.sync.recovered',node=self.node,**previous_failure)
                    previous_failure=None
            except Exception as error:
                failed=True
                evidence=record_failure(error,phase=phase,node=self.node,service=self.service)
                self.failure=f"{evidence['error_code']} ({evidence['error_type']}); trace_id={evidence['trace_id']}"
                previous_failure={'trace_id':evidence['trace_id'],'recovered_phase':evidence['phase'],
                                  'previous_error_code':evidence['error_code']}
                obs.event('library.sync.failed',level=logging.WARNING,**evidence)
                try:self.report('error',self.failure)
                except Exception as report_error:
                    report_evidence=record_failure(report_error,phase='error_status_report',node=self.node,
                        service=self.service,trace_id=evidence['trace_id'])
                    obs.event('library.sync.report_failed',level=logging.WARNING,**report_evidence)
            if (failed or (result and result.get('pending'))) and not self.ready.is_set():self.stop.wait(min(1,value('LIBRARY_SYNC_SECONDS')))
            else:self.stop.wait(value('LIBRARY_SYNC_SECONDS'))


def process_start(pid):
    try:return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
    except FileNotFoundError:return None


def _referenced_packages(root):
    refs=[]
    for marker in (root/'packages').glob('*/*/.package.json'):
        if len(refs) >= 512:
            obs.event('library.abandoned_package_limit',level=logging.WARNING,limit=512)
            return None
        try:
            data=json.loads(marker.read_text());refs.append((int(data['item_id']),int(data['item_version']),marker.parent))
        except (OSError,ValueError,KeyError):return None
    return refs


def retire_cache_status(node):
    """Retire one finite page; a dead process directory preserves retry identity."""
    with db.tx() as cur:
        cur.execute('UPDATE material_process_cache_status FORCE INDEX(idx_material_process_active) '
                    'SET is_deleted=1,mtime=NOW(6) WHERE node=%s AND is_deleted=0 ORDER BY id LIMIT 128',(node,))
        return cur.rowcount<128


# One bounded directory cursor per synchronizer process. An interrupted scan
# starts over safely because every candidate must pass the full checks again.
_scan = None
_scan_base = None


def _page(base):
    global _scan, _scan_base
    if _scan is None or _scan_base != base:
        if _scan is not None:
            _scan.close()
        _scan = os.scandir(base)
        _scan_base = base
    try:
        entries = list(islice(_scan, 64))
    except OSError:
        _scan.close()
        _scan = None
        raise
    if len(entries) < 64:
        _scan.close()
        _scan = None
    return [base / e.name for e in entries if e.name.startswith('process-')]


def collect_abandoned():
    """Coordinate cleanup only. Active package directories remain process-private."""
    base = cache_base()
    with (base / '.abandoned.lock').open('a+b') as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        state = os.fstat(gate.fileno())
        age = time.time() - state.st_mtime
        if state.st_size and 0 <= age < value('LIBRARY_CACHE_CLEANUP_SECONDS'):
            return
        gate.truncate(0)
        gate.write(b'1')
        gate.flush()
        _collect_page(_page(base))


def _in_use(packages):
    keys = sorted({(item, version) for item, version, _ in packages})
    if not keys:
        return False
    with db.tx() as cur:
        if len(keys) == 1:
            return materials.has_active_reference(cur, *keys[0])
        for offset in range(0, len(keys), 64):
            batch = keys[offset:offset + 64]
            probe = ('EXISTS(SELECT 1 FROM material_task_refs FORCE INDEX(idx_material_task_item) '
                     'WHERE item_id=%s AND item_version=%s AND active=1 AND is_deleted=0 LIMIT 1)')
            cur.execute('SELECT ' + ' OR '.join([probe] * len(batch)) + ' AS active',
                        tuple(n for pair in batch for n in pair))
            if cur.fetchone()['active']:
                return True
    return False


def _collect_page(roots):
    from .library_paths import same_lease_file
    for root in roots:
        if root==cache_root() or root.is_symlink():continue
        handles=[]
        try:
            owner=json.loads((root/'.owner.json').read_text())
            if owner['hostname']!=socket.gethostname() or process_start(owner['pid'])==owner['start']:continue
            lock=os.open(root/'.sync.lock',os.O_CREAT|os.O_RDWR,0o600);handles.append(lock);fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            packages=_referenced_packages(root)
            if packages is None:continue
            for item_id,item_version,path in packages:
                lease = os.open(path/'.lease', os.O_RDONLY | os.O_NOFOLLOW)
                handles.append(lease)
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not same_lease_file(path, lease):
                    raise BlockingIOError()
            if _in_use(packages):
                continue
            if owner.get('node'):
                if not retire_cache_status(owner['node']):continue
                with db.tx() as cur:
                    cur.execute('UPDATE material_sync_status SET is_deleted=1,mtime=NOW(6) WHERE node=%s',(owner['node'],))
            trash=cache_base()/('.abandoned-'+uuid.uuid4().hex);os.replace(root,trash);shutil.rmtree(trash)
        except (OSError,ValueError,KeyError,BlockingIOError):continue
        finally:
            for fd in handles:os.close(fd)
