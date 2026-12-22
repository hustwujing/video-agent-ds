"""Forward service signals and rotate bounded child output on the data disk.

Standard library only: may also supervise Redis under its dedicated account.
Only the common service role is visible; no systemd instance identity is used.
"""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import fcntl


SECRET = re.compile(r"(?i)(bearer\s+\S+|(?:sk|ghp|github_pat)[-_][A-Za-z0-9._-]{8,}|(?:password|secret|api[_-]?key|authorization|cookie)\s*[:=]\s*[^\s,]+|https?://[^\s\"'<>?]+\?[^\s\"'<>]+)")


class LockedRotatingFileHandler(RotatingFileHandler):
    """Serialize shared role-log rotation across identical service processes."""
    def __init__(self,filename,*args,**kwargs):
        self.gate=Path(str(filename)+'.lock');super().__init__(filename,*args,**kwargs)
    def emit(self,record):
        with self.gate.open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            if self.stream and Path(self.baseFilename).exists():
                try:
                    if os.fstat(self.stream.fileno()).st_ino!=Path(self.baseFilename).stat().st_ino:
                        self.stream.close();self.stream=self._open()
                except OSError:pass
            if self.shouldRollover(record):self.doRollover()
            logging.FileHandler.emit(self,record)


def rotate_external(path, maximum, backups):
    """Bound an independently opened Nginx log using tail copy and truncation."""
    if not path.is_file():return
    with path.open('r+b') as source:
        try:fcntl.flock(source,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        if os.fstat(source.fileno()).st_size<=maximum:return
        for number in range(backups,1,-1):
            prior=Path(str(path)+'.'+str(number-1))
            if prior.exists():os.replace(prior,Path(str(path)+'.'+str(number)))
        source.seek(-maximum,2)
        with Path(str(path)+'.1').open('wb') as out:
            remaining=maximum
            while remaining:
                block=source.read(min(65536,remaining))
                if not block:break
                out.write(block);remaining-=len(block)
        source.seek(0);source.truncate()


def local_scope():
    # Never interpret another host's or PID namespace's process IDs locally.
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip() + ':' + os.readlink('/proc/self/ns/pid')


def exited(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def publish_inventory(runtime, name, pidfile, child, logger):
    scope = local_scope()
    with (runtime / (name + '.inventory.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with os.scandir(runtime) as entries:
            for index, entry in enumerate(entries):
                if index >= 512:
                    logger.warning('Runtime inventory scan limit reached role=%s', name)
                    break
                match = re.fullmatch(re.escape(name) + r'-([1-9][0-9]{0,9})\.json', entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    with open(entry.path, 'rb') as stream:
                        raw = stream.read(4097)
                    if len(raw) > 4096:
                        continue
                    row = json.loads(raw)
                    if (isinstance(row, dict) and row.get('scope') == scope and row.get('unit') == name
                            and type(row.get('supervisor_pid')) is int and row['supervisor_pid'] == int(match[1])
                            and type(row.get('pid')) is int and 0 < row['pid'] < 2**31
                            and row['supervisor_pid'] < 2**31 and exited(row['supervisor_pid']) and exited(row['pid'])):
                        os.unlink(entry.path)
                        logger.info('Retired stale process inventory role=%s supervisor=%d child=%d',
                                    name, row['supervisor_pid'], row['pid'])
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, RecursionError) as error:
                    logger.warning('Runtime inventory unreadable role=%s error=%s', name, type(error).__name__)
        temporary = pidfile.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(supervisor_pid=os.getpid(), pid=child, unit=name, scope=scope)))
        os.replace(temporary, pidfile)


def main():
    data = Path(os.environ['XIAOBAI_DATA'])
    logs = data/'logs';logs.mkdir(parents=True,exist_ok=True)
    runtime = data/'runtime';runtime.mkdir(parents=True,exist_ok=True)
    name = os.getenv('XIAOBAI_SERVICE','service')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',name):raise ValueError('Invalid service role')
    maximum = int(os.getenv('XIAOBAI_LOG_MAX_BYTES',4*1024**2))
    backups = int(os.getenv('XIAOBAI_LOG_BACKUP_COUNT',3))
    if not 65536<=maximum<=1024**3 or not 1<=backups<=30:raise ValueError('Invalid log limits')
    handler = LockedRotatingFileHandler(logs/(name+'.log'),maxBytes=maximum,backupCount=backups,encoding='utf-8')
    logger = logging.getLogger('service-output');logger.setLevel(logging.INFO);logger.addHandler(handler);logger.propagate=False
    child = None
    stopping = None
    def forward(signum, _):
        nonlocal stopping
        stopping = signum
        if child is not None and child.poll() is None:child.send_signal(signum)
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,forward)
    pidfile = runtime/(name+'-'+str(os.getpid())+'.json')
    try:
        child = subprocess.Popen(sys.argv[1:],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,bufsize=-1)
        publish_inventory(runtime, name, pidfile, child.pid, logger)
        if stopping is not None:forward(stopping,None)
        def collect():
            # readline has a hard cap even when a child emits no newline.
            while raw:=child.stdout.readline(65536):
                logger.info(SECRET.sub('[REDACTED]',raw.decode(errors='replace').rstrip('\r\n')))
        thread = threading.Thread(target=collect,daemon=True);thread.start()
        while True:
            try:
                result = child.wait(timeout=int(os.getenv('XIAOBAI_INGRESS_LOG_ROTATE_SECONDS','5')))
                break
            except subprocess.TimeoutExpired:
                ingress=os.getenv('XIAOBAI_INGRESS_LOG_ROOT')
                if os.getenv('XIAOBAI_SERVICE')=='api' and ingress:
                    try:rotate_external(Path(ingress)/'nginx-error.log',maximum,backups)
                    except OSError as error:logger.warning('Ingress log rotation failure: %s',type(error).__name__)
        thread.join(timeout=2)
        return 128-result if result<0 else result
    except BaseException as error:
        logger.error('Service supervisor failure: %s',type(error).__name__)
        if child is not None and child.poll() is None:
            child.terminate()
            try:child.wait(timeout=10)
            except subprocess.TimeoutExpired:child.kill();child.wait()
        raise
    finally:
        pidfile.unlink(missing_ok=True)
        handler.close()


if __name__=='__main__':sys.exit(main())
