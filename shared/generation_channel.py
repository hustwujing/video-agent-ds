"""Private job-scoped archive RPC. Only the Media Worker can open storage."""
from contextlib import contextmanager
import json
import os
import socket
import tempfile
from pathlib import Path
from threading import Lock
from time import monotonic

from . import storyboard_storage, telemetry
from .errors import OperationError
from .objects import ObjectStore
from .runtime_config import OPTIONS, value
from .settings import DATA
from .storage_budget import require_space

FD_ENV = 'XIAOBAI_GENERATION_ARCHIVE_FD'
MAX_BYTES = OPTIONS['GENERATION_INPUT_MAX_BYTES'][2]
# One outstanding request per CLI, including when design submissions overlap.
_lock = Lock()


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError('Generation archive deadline exceeded')
    return remaining


def _send(sock, data, deadline):
    if not 0 < len(data) <= MAX_BYTES + 1:
        raise ValueError('Invalid generation archive frame')
    sock.settimeout(_remaining(deadline))
    sock.sendall(len(data).to_bytes(4, 'big') + data)


def _receive(sock, deadline):
    def read(length):
        buf = bytearray()
        while len(buf) < length:
            sock.settimeout(_remaining(deadline))
            part = sock.recv(length - len(buf))
            if not part:
                raise ConnectionError('Generation archive channel closed')
            buf.extend(part)
        return bytes(buf)

    size = int.from_bytes(read(4), 'big')
    if not 0 < size <= MAX_BYTES + 1:
        raise ValueError('Invalid generation archive frame')
    return read(size)


def exchange(request, deadline):
    if not _lock.acquire(timeout=_remaining(deadline)):
        raise TimeoutError('Generation archive busy')
    try:
        fd = int(os.environ[FD_ENV])
        os.set_inheritable(fd, False)
        with socket.socket(fileno=os.dup(fd)) as sock:
            try:
                _send(sock, request, deadline)
                response = _receive(sock, deadline)
            except (OSError, ValueError):
                # A partial frame must not be read by another design target.
                sock.shutdown(socket.SHUT_RDWR)
                raise
        if response[:1] != request[:1]:
            raise OSError('Generation archive rejected request')
        return response[1:]
    finally:
        _lock.release()


def _transfer(job, request, deadline, check):
    from .generation_inputs import validate_body, _identity
    from .provider import request_key
    action, data = request[:1], request[1:]
    if action not in (b'P', b'G') or (action == b'P' and len(data) > value('GENERATION_INPUT_MAX_BYTES')):
        raise ValueError('Invalid generation input request')
    message = json.loads(data)
    if not isinstance(message, dict):
        raise ValueError('Missing generation identity')
    identity = _identity(job['id'], message.get('request_key'), message.get('media_kind'),
                         message.get('item_id'), message.get('tier'))
    expected = request_key(job['id'], identity['media_kind'], identity['item_id'], identity['tier'])
    if (message.get('job_id') != job['id'] or identity['request_key'] != expected
            or identity['media_kind'] != job['generation_domain']):
        raise ValueError('Wrong generation request')
    if action == b'P':
        validate_body(message, identity)
        size = len(data)
    else:
        ref = message.get('ref')
        if (not isinstance(ref, dict) or set(ref) != {'sha256', 'size'}
                or type(ref['size']) is not int or not 0 < ref['size'] <= MAX_BYTES):
            raise ValueError('Invalid original input reference')
        ObjectStore.key(ref)
        size = ref['size']
    require_space(DATA / 'tmp', 2 * size + 32768)
    with tempfile.TemporaryDirectory(prefix='generation-input-', dir=DATA / 'tmp') as folder:
        path = Path(folder) / 'input.json'
        options = dict(check=check, deadline=deadline, purpose='generation_input')
        if action == b'P':
            path.write_bytes(data)
            saved = storyboard_storage.run(ObjectStore(), 'put', path, **options)
            return action + json.dumps(saved).encode()
        storyboard_storage.run(ObjectStore(), 'get', path, ref=ref, **options)
        raw = path.read_bytes()
        validate_body(json.loads(raw), identity)
        return action + raw


@contextmanager
def archive_channel(job, env, check):
    if not job or job['kind'] != 'run_generation':
        yield {}
        return
    host, client = socket.socketpair()
    with host, client:
        def serve(cli_deadline):
            deadline = min(cli_deadline, monotonic() + value('GENERATION_INPUT_STORAGE_SECONDS'))
            request = _receive(host, deadline)
            try:
                response = _transfer(job, request, deadline, check)
            except (OperationError, ValueError, OSError, TypeError, RecursionError) as error:
                telemetry.event('generation_input.archive_failed', level=40, job_id=job['id'],
                                error_code='generation_input_archive_failed', error_phase='generation_input',
                                reason=storyboard_storage.error_detail(error))
                response = b'!'

            _send(host, response, deadline)

        env[FD_ENV] = str(client.fileno())
        try:
            yield dict(pass_fds=(client.fileno(),), channel=(host, serve))
        finally:
            env.pop(FD_ENV, None)
