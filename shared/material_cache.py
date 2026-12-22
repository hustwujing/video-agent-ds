"""Per-process rebuildable package-cache inventory; never business authority."""

from shared.error_diagnostics import exception_details, report as diagnostic_event
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import time
import fcntl
import uuid
from contextlib import closing, contextmanager, ExitStack
from threading import Lock

from .library_paths import cache_root
from .runtime_config import value

SCHEMA_VERSION=2
_node=None;_service=None;_pid=None
_initialization_lock=Lock()
_ready_path=None


def configure_node(node,service,pid):
    global _node,_service,_pid
    _node,_service,_pid=node,service,pid


def path():return cache_root()/'cache-state.sqlite'


def _initialize():
    root=cache_root();root.mkdir(parents=True,exist_ok=True);(root/'packages').mkdir(exist_ok=True);staging=root/'package-staging';staging.mkdir(exist_ok=True)
    connection=sqlite3.connect(path(),timeout=5)
    try:
        connection.execute('PRAGMA journal_mode=WAL');connection.execute('PRAGMA synchronous=FULL');connection.execute('PRAGMA busy_timeout=5000')
        connection.executescript('''
        CREATE TABLE IF NOT EXISTS cache_meta(schema_version INTEGER NOT NULL,reconciled_at INTEGER NOT NULL,total_ready_bytes INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS package_cache(id INTEGER PRIMARY KEY AUTOINCREMENT,item_id INTEGER NOT NULL,item_version INTEGER NOT NULL,
          content_sha256 TEXT NOT NULL,package_path TEXT NOT NULL,size_bytes INTEGER NOT NULL DEFAULT 0,state TEXT NOT NULL,
          last_access_at INTEGER NOT NULL,download_started_at INTEGER,ready_at INTEGER,retry_after INTEGER,error_code TEXT,error_message TEXT,
          UNIQUE(item_id,item_version));
        CREATE INDEX IF NOT EXISTS ix_package_cache_lru ON package_cache(state,last_access_at,id);
        ''')
        with connection:
            previous=connection.execute('PRAGMA user_version').fetchone()[0]
            if previous<SCHEMA_VERSION:
                # Controlled local startup migration, before package workers run.
                # A restart after migration uses the atomic counter, never SUM.
                connection.execute('DELETE FROM cache_meta')
                connection.execute("INSERT INTO cache_meta(rowid,schema_version,reconciled_at,total_ready_bytes) VALUES(1,?,?,COALESCE((SELECT SUM(size_bytes) FROM package_cache WHERE state='ready'),0))",(SCHEMA_VERSION,int(time.time())))
            for event,delta in (
                ('INSERT',"CASE WHEN NEW.state='ready' THEN NEW.size_bytes ELSE 0 END"),
                ('UPDATE',"(CASE WHEN NEW.state='ready' THEN NEW.size_bytes ELSE 0 END)-(CASE WHEN OLD.state='ready' THEN OLD.size_bytes ELSE 0 END)"),
                ('DELETE',"-(CASE WHEN OLD.state='ready' THEN OLD.size_bytes ELSE 0 END)"),
            ):
                connection.execute('CREATE TRIGGER IF NOT EXISTS cache_bytes_'+event.lower()+' AFTER '+event+' ON package_cache BEGIN '
                                   "SELECT RAISE(ABORT,'cache byte projection missing') WHERE NOT EXISTS(SELECT 1 FROM cache_meta WHERE rowid=1); "
                                   'UPDATE cache_meta SET total_ready_bytes=total_ready_bytes+('+delta+') WHERE rowid=1; '
                                   "SELECT RAISE(ABORT,'cache byte projection underflow') WHERE (SELECT total_ready_bytes FROM cache_meta WHERE rowid=1)<0; END")
            connection.execute("UPDATE package_cache SET state='error',error_code='interrupted_download',error_message='进程退出时下载尚未完成',retry_after=? WHERE state='downloading'",(int(time.time()),))
            connection.execute('PRAGMA user_version='+str(SCHEMA_VERSION))
        if connection.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise RuntimeError('cache-state SQLite quick_check failed')
    finally:connection.close()
    for child in staging.iterdir():
        if child.is_dir():shutil.rmtree(child)
        else:child.unlink()
    return path()


def _initialize_with_recovery():
    try:return _initialize()
    except sqlite3.DatabaseError as error:
        diagnostic_event('material.cache_database_recovery', **exception_details(error))
        stamp=str(int(time.time()))
        for suffix in ('','-wal','-shm'):
            source=Path(str(path())+suffix)
            if source.exists():os.replace(source,cache_root()/('cache-state.corrupt-'+stamp+suffix))
        return _initialize()


def _publish_inventory():
    global _ready_path
    _ready_path = None
    _ready_path = _initialize_with_recovery()
    return _ready_path


def initialize():
    with _initialization_lock:
        return _publish_inventory()


def ensure_initialized():
    # SQLite creates its file before DDL and quick_check have completed.
    current = path()
    if _ready_path == current and current.is_file():
        return current
    with _initialization_lock:
        if _ready_path == current and current.is_file():
            return current
        return _publish_inventory()


def connect():
    connection=sqlite3.connect(path(),timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout=5000')
        return connection
    except BaseException:
        connection.close()
        raise


def report(item_id,item_version,state,last_access,error=None):
    """Observability only; failure must not change verified package usability."""
    if not _node:return
    from . import db,telemetry as obs
    try:
        with db.tx() as cur:
            cur.execute('INSERT INTO material_process_cache_status(node,service,pid,item_id,item_version,state,last_access_at,error) '
                        'VALUES(%s,%s,%s,%s,%s,%s,FROM_UNIXTIME(%s),%s) ON DUPLICATE KEY UPDATE service=VALUES(service),pid=VALUES(pid),'
                        'state=VALUES(state),last_access_at=VALUES(last_access_at),error=VALUES(error),is_deleted=0,mtime=NOW()',
                        (_node,_service,_pid,item_id,item_version,state,last_access,error))
    except Exception as failure:
        obs.event('material.cache_report_failed',level=logging.WARNING,item_id=item_id,item_version=item_version,
                  cache_state=state,error_type=type(failure).__name__, **exception_details(failure))


@contextmanager
def reserve_space(needed):
    """Reserve across packages/processes before allocating any staging bytes.

    In-flight bytes already on disk are conservatively counted twice. File
    locks identify live reservations without PID reuse or timeout guesses.
    """
    from . import materials
    from .storage_budget import require_space,tree_bytes
    root=cache_root().resolve();base=root.parent
    reservations=base/'.space-reservations';reservations.mkdir(exist_ok=True)
    own=reservations/(uuid.uuid4().hex+'.json');handle=None
    with (reservations/'budget.lock').open('a') as gate:
        fcntl.flock(gate,fcntl.LOCK_EX)
        total=local=0
        for path_ in reservations.glob('*.json'):
            with path_.open('r') as existing:
                try:fcntl.flock(existing,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    reservation=json.load(existing);total+=reservation['bytes']
                    if reservation['root']==str(root):local+=reservation['bytes']
                else:path_.unlink()
        if tree_bytes(root)+local+needed>value('LIBRARY_CACHE_MAX_BYTES'):
            raise materials.MaterialError('本进程素材缓存空间达到上限，请等待未使用缓存清理后重试')
        if tree_bytes(base)+total+needed>value('LIBRARY_TOTAL_CACHE_MAX_BYTES'):
            raise materials.MaterialError('本机素材缓存总预算已满，请等待其他进程缓存清理后重试')
        require_space(base,total+needed)
        handle=own.open('x+');fcntl.flock(handle,fcntl.LOCK_EX)
        json.dump({'root':str(root),'bytes':needed},handle);handle.flush()
    try:yield
    finally:
        with (reservations/'budget.lock').open('a') as gate:
            fcntl.flock(gate,fcntl.LOCK_EX)
            own.unlink(missing_ok=True);handle.close()


def ensure(item_id,item_version):
    """Return an extracted immutable package, downloading exactly once per process."""
    from . import db,materials
    from .objects import ObjectStore, digest
    with db.tx() as cur:
        cur.execute('SELECT descriptor,content_sha256 FROM material_item_versions WHERE item_id=%s AND item_version=%s AND is_deleted=0',(item_id,item_version));row=cur.fetchone()
        if not row:raise materials.MaterialError('素材版本不存在')
        cur.execute('SELECT 1 FROM material_revocations WHERE item_id=%s AND (item_version IS NULL OR item_version=%s) AND is_deleted=0 LIMIT 1',(item_id,item_version))
        if cur.fetchone():raise materials.MaterialError('该素材版本已被强制下架，请更换素材')
    descriptor = db.decode(row['descriptor'])
    ref = materials.private_ref(descriptor.get('package_ref'))
    sha = ref['sha256']
    matches = row['content_sha256'] in (None, sha)
    now = int(time.time())
    needed=int(ref.get('size',0))+int(descriptor.get('size_bytes',0))+value('LIBRARY_ZIP_DIRECTORY_BYTES')+1024**2
    destination=cache_root()/'packages'/str(item_id)/(str(item_version)+'-'+sha)
    locks=cache_root()/'package-locks';locks.mkdir(exist_ok=True)
    with (locks/(str(item_id)+'-'+str(item_version)+'.lock')).open('a') as lock,ExitStack() as reservation:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with closing(connect()) as state:
            cached=state.execute('SELECT state,package_path,last_access_at,content_sha256 FROM package_cache WHERE item_id=? AND item_version=?',(item_id,item_version)).fetchone()
            if cached and cached['state']=='ready' and cached['content_sha256']==sha and Path(cached['package_path'])==destination and Path(cached['package_path']).is_dir() and (Path(cached['package_path'])/'.package.json').is_file():
                if not matches:
                    raise materials.MaterialError('素材包校验值不一致')
                if now-cached['last_access_at']>=60:
                    with state:state.execute('UPDATE package_cache SET last_access_at=? WHERE item_id=? AND item_version=?',(now,item_id,item_version))
                    report(item_id,item_version,'ready',now)
                return Path(cached['package_path'])
            reservation.enter_context(reserve_space(needed))
            with state:state.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,state,last_access_at,download_started_at) VALUES(?,?,?,?, 'downloading',?,?) ON CONFLICT(item_id,item_version) DO UPDATE SET content_sha256=excluded.content_sha256,package_path=excluded.package_path,state='downloading',download_started_at=excluded.download_started_at,error_code=NULL,error_message=NULL",
                                     (item_id,item_version,sha,str(destination),now,now))
        report(item_id,item_version,'downloading',now)
        staging=cache_root()/'package-staging'/(str(item_id)+'-'+str(item_version)+'-'+str(os.getpid()))
        shutil.rmtree(staging,ignore_errors=True);staging.mkdir(parents=True)
        try:
            if not matches:
                raise materials.MaterialError('素材包校验值不一致')
            archive = staging / 'package.zip'
            ObjectStore(ref.get("storage")).get(ref, archive)
            if digest(archive)!={'sha256':sha,'size':ref['size']}:raise materials.MaterialError('素材包校验值不一致')
            from zipfile import ZipFile
            with ZipFile(archive) as package:
                if sum(info.file_size for info in package.infolist())+archive.stat().st_size>needed:
                    raise materials.MaterialError('素材包展开大小超过已预留空间')
            unpacked=staging/'unpacked';unpacked.mkdir();materials.unpack(archive,unpacked)
            source=unpacked/'files'
            if not source.is_dir():raise materials.MaterialError('素材包缺少 files 目录')
            (source/'.package.json').write_text(json.dumps({'item_id':item_id,'item_version':item_version,'content_sha256':sha,'size_bytes':descriptor.get('size_bytes',0)}))
            (source/'.lease').touch()
            destination.parent.mkdir(parents=True,exist_ok=True)
            if destination.exists():shutil.rmtree(destination)
            os.replace(source,destination)
            size=descriptor.get('size_bytes',0);now=int(time.time())
            with closing(connect()) as state:
                with state:state.execute("UPDATE package_cache SET state='ready',size_bytes=?,last_access_at=?,ready_at=?,error_code=NULL,error_message=NULL WHERE item_id=? AND item_version=?",
                                         (size,now,now,item_id,item_version))
            report(item_id,item_version,'ready',now);return destination
        except Exception as error:
            retry=int(time.time())+60
            with closing(connect()) as state:
                with state:state.execute("UPDATE package_cache SET state='error',retry_after=?,error_code=?,error_message=? WHERE item_id=? AND item_version=?",
                                         (retry,type(error).__name__,str(error)[:500],item_id,item_version))
            report(item_id,item_version,'error',int(time.time()),str(error)[:500]);raise
        finally:shutil.rmtree(staging,ignore_errors=True)


def lease_package(item_id,item_version):
    """Close the ensure->open gap against per-entry GC; caller owns the FD."""
    from .library_paths import same_lease_file
    ensure_initialized()
    for _ in range(3):
        package=ensure(item_id,item_version)
        locks=cache_root()/'package-locks';locks.mkdir(exist_ok=True)
        with (locks/(str(item_id)+'-'+str(item_version)+'.lock')).open('a') as entry:
            fcntl.flock(entry,fcntl.LOCK_EX)
            try:fd=os.open(package/'.lease',os.O_RDONLY)
            except FileNotFoundError:continue
            try:
                fcntl.flock(fd,fcntl.LOCK_SH)
                if same_lease_file(package,fd):return package,fd
            except BaseException:
                os.close(fd);raise
            os.close(fd)
    raise FileNotFoundError('素材缓存正在清理，请重试')


def cleanup():
    """Serialize GC with readers and reference writers before detaching a package."""
    from . import db,materials
    now=int(time.time());limit=value('LIBRARY_CACHE_MAX_BYTES');high=limit*value('LIBRARY_CACHE_HIGH_WATERMARK_PERCENT')//100;low=limit*value('LIBRARY_CACHE_LOW_WATERMARK_PERCENT')//100
    with closing(connect()) as state:
        counter=state.execute('SELECT total_ready_bytes FROM cache_meta WHERE rowid=1').fetchone()
        if counter is None or counter[0]<0:raise RuntimeError('Cache byte projection missing or negative')
        total=counter[0]
        rows=state.execute("SELECT item_id,item_version,package_path,size_bytes,last_access_at FROM package_cache WHERE state='ready' ORDER BY last_access_at,id LIMIT ?",
                           (value('LIBRARY_CACHE_GC_BATCH_SIZE'),)).fetchall()
    for snapshot in rows:
        expired=now-snapshot['last_access_at']>=value('LIBRARY_PACKAGE_CACHE_TTL_SECONDS')
        if not expired and total<=high:continue
        with db.tx() as cur:
            if materials.has_active_reference(cur,snapshot['item_id'],snapshot['item_version']):continue
        locks=cache_root()/'package-locks';locks.mkdir(exist_ok=True)
        trash=None;fd=None
        with (locks/(str(snapshot['item_id'])+'-'+str(snapshot['item_version'])+'.lock')).open('a') as entry:
            fcntl.flock(entry,fcntl.LOCK_EX)
            with closing(connect()) as state:
                row=state.execute("SELECT item_id,item_version,package_path,size_bytes,last_access_at FROM package_cache WHERE item_id=? AND item_version=? AND state='ready'",(snapshot['item_id'],snapshot['item_version'])).fetchone()
            if not row or row['last_access_at']!=snapshot['last_access_at']:continue
            root=Path(row['package_path']);packages=(cache_root()/'packages').resolve()
            if root.is_symlink() or root.resolve()==packages or not root.resolve().is_relative_to(packages):continue
            try:
                try:fd=os.open(root/'.lease',os.O_RDONLY)
                except FileNotFoundError:pass
                if fd is not None:
                    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:continue
                    from .library_paths import same_lease_file
                    if not same_lease_file(root,fd):continue
                with db.tx() as cur:
                    if materials.has_active_reference(cur,row['item_id'],row['item_version'],lock=True):continue
                    trash=cache_root()/'package-trash'/uuid.uuid4().hex;trash.parent.mkdir(exist_ok=True)
                    if root.exists():os.replace(root,trash)
                    with closing(connect()) as state:
                        with state:state.execute("UPDATE package_cache SET state='absent',size_bytes=0,package_path='',last_access_at=? WHERE item_id=? AND item_version=?",(now,row['item_id'],row['item_version']))
                total-=row['size_bytes'];report(row['item_id'],row['item_version'],'absent',now)
            finally:
                if fd is not None:os.close(fd)
        if trash is not None:shutil.rmtree(trash,ignore_errors=True)
        if total<=low and not expired:break
