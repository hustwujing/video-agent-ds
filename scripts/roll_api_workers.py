"""Linux Uvicorn worker rotation for compatible code-only releases."""
import argparse
import fcntl
import http.client
import os
from pathlib import Path
import re
import signal
import subprocess
import time

UNIT = 'updream-video-ds-api.service'
ROOT = Path(__file__).resolve().parents[1]


def children(pid):
    return {int(v) for v in Path(f'/proc/{pid}/task/{pid}/children').read_text().split()}


def owned_sockets(pid):
    result = {}
    for fd in Path(f'/proc/{pid}/fd').iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target.startswith('socket:['):
            result[target] = fd.name
    return result


def accepting(pid, listener):
    """Require the inherited listener registered with an event loop, not just open."""
    root = Path('/proc') / str(pid)
    fd = owned_sockets(pid).get(listener)
    if not fd:
        return False
    for entry in (root / 'fd').iterdir():
        try:
            if os.readlink(entry) != 'anon_inode:[eventpoll]':
                continue
            with (root / 'fdinfo' / entry.name).open() as info:
                for line in info:
                    match = re.match(r'tfd:\s+(\d+) events:\s*([0-9a-fA-F]+)', line)
                    if match and match[1] == fd and int(match[2], 16) & 1:
                        return True
        except FileNotFoundError:
            continue
    return False


def ready_set(master, listener):
    return {pid for pid in children(master) if accepting(pid, listener)}


def health(port):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        connection.request('GET', '/healthz')
        if connection.getresponse().status != 200:
            raise RuntimeError('API health probe failed')
    finally:
        connection.close()


def rotate(master, port, count, *, apply=False, timeout=180):
    if count < 2:
        raise RuntimeError('At least two local workers required')
    with Path(f'/proc/{master}/stat').open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        inherited = owned_sockets(master)
        shared = [s for s in inherited if len(ready_set(master, s)) == count]
        if len(shared) != 1:
            raise RuntimeError('Expected exactly one shared accepting socket')
        listener, = shared
        expected = ready_set(master, listener)
        if len(expected) != count:
            raise RuntimeError('API workers changed during preflight')
        health(port)
        print('ready', sorted(expected), flush=True)
        if not apply:
            return expected
        for old in sorted(expected):
            health(port)
            handle = os.pidfd_open(old)
            try:
                if ready_set(master, listener) != expected:
                    raise RuntimeError('API worker set changed before drain')
                signal.pidfd_send_signal(handle, signal.SIGTERM)
            finally:
                os.close(handle)
            deadline = time.monotonic() + timeout
            survivors = expected - {old}
            while time.monotonic() < deadline:
                time.sleep(max(0, min(.2, deadline - time.monotonic())))
                try:
                    current = ready_set(master, listener)
                except FileNotFoundError:
                    continue
                if not survivors <= current:
                    raise RuntimeError('Another worker stopped accepting requests')
                if old not in children(master) and len(current) == count and old not in current:
                    health(port)
                    print('replaced', old, 'ready', sorted(current), flush=True)
                    expected = current
                    break
            else:
                raise TimeoutError('Drain timed out. Remaining workers left untouched')
        return expected


def main():
    from shared.runtime_config import allocation
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true',
                        help='Gracefully rotate API children one at a time. Default is a read-only check.')
    args = parser.parse_args()
    runner = int(subprocess.check_output(['systemctl','show',UNIT,'-p','MainPID','--value'],timeout=5))
    master, = children(runner)
    parent = Path('/proc') / str(master)
    command = (parent / 'cmdline').read_bytes().split(b'\0')
    if command[1:3] != [b'-m', b'api.server'] or not (parent / 'cwd').samefile(ROOT):
        raise RuntimeError('Unexpected API supervisor or deployment root')
    inherited = dict(pair.split(b'=',1) for pair in (parent / 'environ').read_bytes().split(b'\0')
                     if pair.startswith(b'XIAOBAI_') and b'=' in pair)
    configured = {k:v for k,v in os.environb.items() if k.startswith(b'XIAOBAI_')}
    if not configured or inherited != configured:
        raise RuntimeError('API environment changed. Child-only rotation is unsafe')
    count = allocation('API_INSTANCE_COUNT','API_DEPLOYMENT_COUNT')
    rotate(master, int(os.getenv('XIAOBAI_API_PORT','3458')), count, apply=args.apply)


if __name__ == '__main__':
    main()
