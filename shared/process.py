"""Reach the subprocess and its descendants on timeouts and cancellation."""
import os
import signal
import subprocess
from time import monotonic


def kill_group(process, sig=signal.SIGTERM):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def run(argv, *, timeout, check=None, **kwargs):
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as proc:
        deadline = monotonic() + timeout
        try:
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
            kill_group(proc)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            kill_group(proc, signal.SIGKILL)
            raise
