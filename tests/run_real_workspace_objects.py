"""Isolated BOSS snapshot with one lost PUT receipt. No model, SQL or service calls."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import sys
import tempfile
from time import monotonic
import traceback
from unittest.mock import patch
from urllib.parse import urlsplit

import h11

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.real_machine_hooks import DirectToolEvidence
from shared import direct_storage as wire, storyboard_storage
from shared.direct_bos import _destination
from shared.objects import ObjectStore, digest
from shared.runtime_config import value
from shared.storage_budget import BOSS_ORIGIN, require_shared_object_store
from shared.transfers import remaining


SELECTOR = 'workspace_snapshot_lost_put_receipt'
SIZE = 43876


def save(folder, name, **fields):
    with (folder / name).open('xb') as stream:
        stream.write(json.dumps(fields, ensure_ascii=True).encode())
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def control(store, ref, method):
    """Test-only HEAD / DELETE, exact preallocated keys, one bounded exchange."""
    target = urlsplit(BOSS_ORIGIN)
    original, signed_get = wire._signed(store, 'GET', ref, workspace=(store.bucket, store.key(ref)))
    assert original == target and method in ('DELETE', 'HEAD')
    request = wire._signed_request(target, signed_get.target.decode(), method, ref,
                                  store.client._request_signer._credentials, store.client.meta.region_name)
    deadline = monotonic() + value('TRANSFER_SECONDS')

    def headers(code, fields):
        # No body or header values enter diagnostics.
        assert (method == 'HEAD' and code == 404) or (method == 'DELETE' and code in (200, 204))

    async def reject(data):
        raise ValueError('unexpected cleanup payload')

    async with asyncio.timeout(min(remaining(deadline), value('BOS_CONNECT_TIMEOUT'))):
        address = await _destination(target, 80, deadline, slots=wire._WORKSPACE_DNS)
        reader, writer = await asyncio.open_connection(address, 80, family=socket.AF_INET, limit=65536)
    try:
        protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
        await wire._send(protocol, writer, request, None, 0, deadline)
        await wire._receive(protocol, reader, deadline, headers, reject, submitted=False)
    finally:
        writer.transport.abort()


class Probe:
    def __init__(self, store, prefix, workspace):
        self.store = store
        self.prefix = prefix
        self.source, self.dest = workspace / 'original', workspace / 'hydrated'
        self.source.mkdir()
        self.refs = {}
        self.wire_ids = {}
        for name, length in [('a-empty', 0), ('b-content', SIZE)]:
            source = self.source / name
            source.write_bytes(secrets.token_bytes(length))
            ref = self.refs[name] = digest(source)
            self.wire_ids[('/' + store.bucket + '/' + store.key(ref)).encode()] = name
        self.calls, self.replies = [], []
        self.sent, self.received = wire._send, wire._receive
        self.injected = 0

    async def send(self, protocol, writer, request, *args, **kwargs):
        name = self.wire_ids[request.target]
        method = request.method.decode()
        assert method in ('GET', 'PUT')
        headers = dict(request.headers)
        assert b'expect' not in headers and headers[b'connection'] == b'close'
        if method == 'PUT':
            assert (method, name) not in self.calls
            assert headers[b'x-amz-content-sha256'].decode() == self.refs[name]['sha256']
            assert int(headers[b'content-length']) == self.refs[name]['size']
        self.calls.append((method, name))
        await self.sent(protocol, writer, request, *args, **kwargs)

    async def receive(self, *args, **kwargs):
        # Read and validate the real reply first. Drop only its return to the caller.
        await self.received(*args, **kwargs)
        self.replies.append(self.calls[-1])
        if self.calls[-1] == ('PUT', 'b-content'):
            self.injected += 1
            raise TimeoutError('injected after valid BOSS response')

    def snapshot(self):
        return self.store.snapshot(self.source, portable=True, max_files=2, max_changes=2)

    def hydrate(self, manifest):
        self.store.hydrate(manifest, self.dest, portable=True)
        return {name: digest(self.dest / name) for name in self.refs}

    def host_read(self, purpose, page=None):
        ref = self.refs['b-content']
        dest = self.dest / purpose
        observed = storyboard_storage.run(self.store, 'get', dest, ref=ref, purpose=purpose,
                                          deadline=monotonic()+30, byte_range=page)
        assert observed == ref
        expected = (self.source / 'b-content').read_bytes()
        if page is not None:
            expected = expected[page[0]:page[1]+1]
        assert digest(dest) == dict(size=len(expected), sha256=hashlib.sha256(expected).hexdigest())
        return len(expected)

    def dedicated(self):
        assert self.calls == self.replies
        assert self.calls == [('PUT','a-empty'), ('PUT','b-content'), ('GET','b-content'),
                              ('GET','a-empty'), ('GET','b-content')]
        return dict(request_sent=len(self.calls))

    def unique(self):
        puts = [name for method, name in self.calls if method == 'PUT']
        assert self.injected == 1 and len(puts) == len(set(puts)) == len(self.refs)
        return dict(submit_count=len(puts), failed_attempt=self.injected)

    def identity(self, manifest, restored):
        assert self.refs == manifest == restored
        assert len(self.wire_ids) == len(self.refs)
        assert self.calls[1][1] == self.calls[2][1]
        return dict(matched_count=len(restored), actual_bytes=sum(r['size'] for r in restored.values()))

    async def exact(self, method):
        assert os.environ['XIAOBAI_BOS_PREFIX'] == self.prefix
        for ref in self.refs.values():
            key = self.store.key(ref)
            assert key.startswith(self.prefix + '/runtime/sha256/')
            assert ('/' + self.store.bucket + '/' + key).encode() in self.wire_ids
            await control(self.store, ref, method)
        return len(self.refs)


def run():
    if not __debug__ or os.getenv('XIAOBAI_RUN_REAL_WORKSPACE_OBJECTS') != '1':
        raise ValueError('Requires explicit isolated BOSS authorization')
    require_shared_object_store()
    os.umask(0o077)
    ident = secrets.token_hex(16)
    base = ROOT / '.data'
    assert base.resolve() == base
    parent = base / 'workspace-probes'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = parent.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
    folder = parent / ident
    folder.mkdir(mode=0o700)
    prefix = os.environ['XIAOBAI_BOS_PREFIX'] + '/probes/' + ident

    def count(n):
        return dict(result_category='verified', resource_count=n)

    with DirectToolEvidence(SELECTOR, {'execution_id':ident}) as trace, \
            patch.dict(os.environ, XIAOBAI_BOS_PREFIX=prefix), tempfile.TemporaryDirectory(dir=folder) as temp:
        store = ObjectStore(retry_attempts=0)
        try:
            probe = Probe(store, prefix, Path(temp))
            save(folder, 'intent', execution=ident, refs=probe.refs,
                 location_sha256=hashlib.sha256((store.bucket + '/' + prefix).encode()).hexdigest())
            trace.call('boss.require_absent', lambda: asyncio.run(probe.exact('HEAD')), count)
            with patch.object(wire, '_send', probe.send), patch.object(wire, '_receive', probe.receive):
                manifest = trace.call('ObjectStore.snapshot', probe.snapshot, lambda refs:count(len(refs)),
                                      injection_point=SELECTOR)
                restored = trace.call('ObjectStore.hydrate', lambda:probe.hydrate(manifest),
                                      lambda refs:count(len(refs)))
            trace.assertion('dedicated_tools_first', probe.dedicated)
            trace.assertion('no_duplicate_side_effects', probe.unique)
            trace.assertion('original_identity_preserved', lambda:probe.identity(manifest, restored))
            events = [item['event'] for item in trace.collector.observations]
            assert events.count('object.put.unknown') == events.count('object.put.reconciled') == 1
            assert events.count('object.put.end') == events.count('object.get.end') == 2
            def size(n):
                return dict(result_category='verified', actual_bytes=n)
            whole = trace.call('storyboard_storage.get', lambda:probe.host_read('plan_upload'), size)
            page = trace.call('storyboard_storage.range', lambda:probe.host_read('script_writer', [1023, 8192]), size)
            assert whole == SIZE and page == 7170
            save(folder, 'verified', execution=ident, exchanges=probe.replies, host_read=whole, page=page)
            trace.call('boss.delete_verified', lambda:asyncio.run(probe.exact('DELETE')), count)
            removed = trace.call('boss.verify_removed', lambda:asyncio.run(probe.exact('HEAD')), count)
            save(folder, 'cleaned', execution=ident, objects=removed)
        finally:
            store.client.close()


if __name__ == '__main__':
    try:
        run()
    except Exception as error:
        frames = [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-6:]]
        print('Workspace probe stopped', type(error).__name__, frames, file=sys.stderr)
        raise SystemExit(1) from None
