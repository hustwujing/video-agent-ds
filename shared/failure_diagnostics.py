"""Private, bounded CLI exception evidence independent of DEBUG logging."""
import fcntl
import hashlib
import json
import os
import stat
import time

from .settings import DATA
from . import telemetry as obs

MAX_BYTES = 4 * 1024**2
BACKUPS = 2
MAX_RECORD_BYTES = 16384
NAME = 'cli-failures.jsonl'


def _text(value,limit):
    value=value[:limit]
    while len(json.dumps(value,ensure_ascii=False).encode())>limit:
        value=value[:len(value)//2]
    return value


def _open(directory, name, flags):
    fd=os.open(name,flags|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,0o600,dir_fd=directory)
    info=os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise OSError('Invalid private diagnostic file')
    return fd


def _append(raw, *, name=NAME):
    if name not in {NAME, 'material-sync-failures.jsonl'}:
        raise ValueError('Unknown private diagnostic sink')
    root=DATA/'diagnostics';root.mkdir(mode=0o700,exist_ok=True)
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        info=os.fstat(directory)
        if info.st_uid!=os.getuid() or info.st_mode & 0o077:
            raise OSError('Invalid private diagnostic directory')
        lock=_open(directory,name+'.lock',os.O_CREAT|os.O_RDWR)
        try:
            deadline=time.monotonic()+0.05
            while True:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:raise
                    time.sleep(0.002)
            fd=_open(directory,name,os.O_CREAT|os.O_WRONLY|os.O_APPEND)
            try:
                if os.fstat(fd).st_size+len(raw)>MAX_BYTES:
                    for suffix in range(BACKUPS,0,-1):
                        source=name if suffix==1 else name+'.'+str(suffix-1)
                        try:
                            prior=_open(directory,source,os.O_RDONLY)
                        except FileNotFoundError:
                            continue
                        os.close(prior)
                        os.replace(source,name+'.'+str(suffix),src_dir_fd=directory,dst_dir_fd=directory)
                    os.close(fd);fd=None
                    fd=_open(directory,name,os.O_CREAT|os.O_WRONLY|os.O_APPEND)
                remaining=memoryview(raw)
                while remaining:
                    written=os.write(fd,remaining)
                    if written<=0:raise OSError('Incomplete diagnostic write')
                    remaining=remaining[written:]
            finally:
                if fd is not None:os.close(fd)
        finally:
            os.close(lock)
    finally:
        os.close(directory)


def record(operation, completed, value):
    """Never replace the business outcome if storage or locking fails.

    Only exception fields are retained. Raw streams may contain user content or
    model reasoning; keep their size/hash instead of copying them into the sink.
    """
    try:
        error=value.get('error') if isinstance(value,dict) else None
        error=error if isinstance(error,dict) else {}
        selected={key:_text(error[key],4096 if key=='message' else 160)
                  for key in ('type','code','phase','message') if isinstance(error.get(key),str)}
        frames=error.get('frames')
        if isinstance(frames,list):
            selected['frames']=[{key:_text(frame[key],120) if isinstance(frame[key],str) else frame[key]
                for key in ('file','function','line') if key in frame and type(frame[key]) in (str,int)}
                for frame in frames[-8:] if isinstance(frame,dict)]
        context={key:str(val)[:128] for key,val in obs.context.get().items()
                 if key in ('trace_id','conversation_id','job_id','turn_id')}
        row={'ts':time.time(),'service':obs.service[:80],'operation':str(operation)[:80],
             **context,'exit_code':completed.returncode,'error':obs.scrub(selected)}
        for name in ('stdout','stderr'):
            raw=getattr(completed,name) or b''
            row[name+'_bytes']=len(raw);row[name+'_sha256']=hashlib.sha256(raw).hexdigest()
        raw=(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n').encode()
        if len(raw)>MAX_RECORD_BYTES:
            row['error']['message']=row['error'].get('message','').encode()[:4096].decode(errors='ignore')
            row['truncated']=True
            raw=(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n').encode()
        if len(raw)>MAX_RECORD_BYTES:raise ValueError('Diagnostic record exceeds bound')
        _append(raw)
        obs.event('cli.failure_evidence.saved',operation=operation,evidence_sha256=hashlib.sha256(raw).hexdigest())
        return True
    except Exception as error:
        try:
            obs.event('cli.failure_evidence.failed',operation=str(operation)[:80],error_type=type(error).__name__)
        except Exception:
            pass
        return False
