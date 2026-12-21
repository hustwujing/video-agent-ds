"""Reach the subprocess and its descendants on timeouts and cancellation."""
import os
import signal
import selectors
import subprocess
from time import monotonic

from .error_diagnostics import best_effort, infrastructure_warning


def kill_group(process, sig=signal.SIGTERM):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


class OutputLimitExceeded(RuntimeError):pass


def _stream(proc,argv,timeout,check,on_stderr,output_limit,channel=None):
    deadline=monotonic()+timeout;next_check=0;buffers={'stdout':bytearray(),'stderr':bytearray()};pending=bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout,selectors.EVENT_READ,'stdout');selector.register(proc.stderr,selectors.EVENT_READ,'stderr')
        if channel:
            selector.register(channel[0], selectors.EVENT_READ, 'channel')
        while len(selector.get_map()) > int(bool(channel)):
            now=monotonic()
            if check and now>=next_check:check();now=monotonic();next_check=now+.35
            remaining=deadline-now
            if remaining<=0:raise subprocess.TimeoutExpired(argv[0],timeout)
            wait=min(remaining,max(0,next_check-now)) if check else remaining
            for key,_ in selector.select(wait):
                if key.data == 'channel':
                    channel[1](deadline)
                    continue
                chunk=os.read(key.fileobj.fileno(),65536)
                if not chunk:selector.unregister(key.fileobj);continue
                buffers[key.data].extend(chunk)
                if output_limit and sum(map(len,buffers.values()))>output_limit:raise OutputLimitExceeded('CLI output exceeds configured byte budget')
                if key.data=='stderr':
                    pending.extend(chunk)
                    while (end:=pending.find(b'\n'))>=0:
                        line=bytes(pending[:end]);del pending[:end+1];on_stderr(line)
        if pending:on_stderr(bytes(pending))
        proc.wait(timeout=max(.001,deadline-monotonic()))
        if check:check()
        return subprocess.CompletedProcess(argv,proc.returncode,bytes(buffers['stdout']),bytes(buffers['stderr']))


def run_child(argv, *, timeout, output_limit):
    """Capture a leaf process inside an already supervised CLI process group.

    Only for direct media binaries without descendants. The host can still
    terminate the entire job group on lease loss while the CLI is blocked.
    """
    if timeout <= 0 or output_limit <= 0:
        raise ValueError("A child process requires finite time and output budgets")
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            return _stream(proc, argv, timeout, None, lambda line: None, output_limit)
        except BaseException:
            proc.kill()
            proc.wait()
            raise


def run(argv, *, timeout, check=None,on_stderr=None,output_limit=None,channel=None, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as proc:
        deadline = monotonic() + timeout
        try:
            if on_stderr is not None:return _stream(proc,argv,timeout,check,on_stderr,output_limit,channel)
            while True:
                if check:
                    check()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv[0], timeout)
                try:
                    output, stderr = proc.communicate(timeout=min(remaining, 0.35) if check else remaining)
                except subprocess.TimeoutExpired:
                    if not check:
                        raise
                else:
                    if check:
                        check()
                    return subprocess.CompletedProcess(argv, proc.returncode, output, stderr)
        except BaseException:
            best_effort('process_terminate',kill_group,proc)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            except OSError as error:
                infrastructure_warning('process_wait',error)
            best_effort('process_kill',kill_group,proc,signal.SIGKILL)
            raise
