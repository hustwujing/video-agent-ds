"""Compare identical pressure in clean worker processes. No real network or DB."""
import asyncio
from contextlib import AsyncExitStack, contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Lock, get_ident
from time import monotonic
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
DEFAULT = dict(network=15, dns=15, sql=4, file=4, storage=4, verify=2, renew=4)
CUSTOM = dict(network=19, dns=22, sql=7, file=4, storage=10, verify=13, renew=16)
BURST = 18
WORK = 5


class Meter:
    """Count entries inside actual operations, independent of executor internals."""
    def __init__(self):
        self.lock = Lock()
        self.threads = set()
        self.active = self.peak = self.count = 0
        self.release = Event()

    @contextmanager
    def entered(self):
        with self.lock:
            self.threads.add(get_ident())
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.count += 1
        try:
            yield
        finally:
            with self.lock:
                self.active -= 1

    def block(self):
        with self.entered():
            if not self.release.wait(timeout=7):
                raise TimeoutError('worker gate stalled')


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(.005)


def burst(fn, count=WORK):
    return [asyncio.create_task(fn()) for _ in range(count)]


async def dns_pressure(http, meter, cap, records):
    def blocked(*args, **kwargs):
        meter.block()
        return records

    with patch.object(socket, 'getaddrinfo', blocked):
        calls = burst(lambda: http._address('probe.invalid', monotonic()+6), BURST)
        try:
            await until(lambda: meter.active == cap and sum(t.done() for t in calls) == BURST-cap)
            # Cancelling a waiter must not hand out the still-running resolver's permit.
            waiting = next(t for t in calls if not t.done())
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            with unittest.TestCase().assertRaisesRegex(OSError, 'resolver busy'):
                await http._address('probe.invalid', monotonic()+2)
        finally:
            meter.release.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert sum(isinstance(r, OSError) for r in results) == BURST-cap
        assert results.count(records[0][4][0]) == cap-1
        await until(lambda: meter.active == 0)
        assert await http._address('probe.invalid', monotonic()+2) == records[0][4][0]


async def admission_and_storage(local, slots):
    # Exercise the step admission and async storage gates separately from
    # transport connections and the blocking object-store pool.
    for kind in ('network', 'storage'):
        held, gate = Meter(), asyncio.Event()

        @local.admitted_step
        async def admitted():
            with held.entered():
                await gate.wait()

        async def transfer():
            async with local.limit_io('storage', monotonic()+3):
                with held.entered():
                    await gate.wait()

        run = admitted if kind == 'network' else transfer
        calls = burst(run, BURST if kind == 'network' else WORK)
        cap = slots[kind]
        try:
            await until(lambda: held.active == cap)
            pending = next(t for t in calls if not t.done())
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            if kind == 'network':
                calls.append(asyncio.create_task(run()))
            await until(lambda: held.count == cap+1 and held.active == cap)
        finally:
            gate.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert held.peak == cap and not held.active
        assert sum(isinstance(r, asyncio.CancelledError) for r in results) == 1
        assert results.count(None) == (cap if kind == 'network' else WORK-1)


async def worker_pressure(local, meters, slots):
    from direct_loop import keep_lease
    from shared import lease

    files, sql, renew = (meters[k] for k in ('file', 'sql', 'renew'))
    file_calls = burst(lambda: local.run_local(files.block))
    sql_calls = burst(lambda: local.run_sql(sql.block))

    renewed = set()

    def pulse(table, resource_id, token, duration):
        renew.block()
        with renew.lock:
            renewed.add(resource_id)
        return True, False

    try:
        await until(lambda: files.active == slots['file'] and sql.active == slots['sql'])
        file_calls[0].cancel()
        await asyncio.sleep(.02)
        assert not file_calls[0].done()
        # All file and SQL workers and all HTTP connections remain occupied.
        with patch.object(lease, 'lease_settings', return_value=(30, .05)), \
                patch.object(lease, '_renew_once', pulse):
            async with AsyncExitStack() as stack:
                for index in range(WORK):
                    await stack.enter_async_context(keep_lease(dict(id=str(index), lease='fixture')))
                await until(lambda: renew.active == slots['renew'])
                renew.release.set()
                await until(lambda: len(renewed) == WORK and renew.active == 0)
                assert files.active == slots['file'] and sql.active == slots['sql']
    finally:
        for meter in (renew, files, sql):
            meter.release.set()
        results = await asyncio.gather(*file_calls, *sql_calls, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError) and results[1:] == [None]*(2*WORK-1)

    storage = meters['storage']
    calls = burst(lambda: local.run_storage(storage.block))
    try:
        await until(lambda: storage.active == slots['storage'])
        await asyncio.sleep(.03)
    finally:
        storage.release.set()
        await asyncio.gather(*calls)
    groups = [meter.threads for meter in (files, sql, renew, storage)]
    assert len(set.union(*groups)) == sum(map(len, groups))
    assert get_ident() not in set.union(*groups)


async def probe_pressure(outputs, meter, cap):
    # Real session leaders and pipes. A one-byte gate replaces the media decoder.
    read, write = os.pipe()
    capture = outputs._capture

    async def observe(proc, deadline):
        with meter.entered():
            return await capture(proc, deadline)

    argv = [sys.executable, '-I', '-c', f'import os; os.write(1, os.read({read}, 1))']
    try:
        with patch.object(outputs, '_capture', observe):
            calls = burst(lambda: outputs._probe(argv, read, monotonic()+5))
            try:
                await until(lambda: meter.active == cap)
                await asyncio.sleep(.06)
            finally:
                os.write(write, b'x'*WORK)
                assert await asyncio.gather(*calls) == [b'x']*WORK
    finally:
        os.close(read)
        os.close(write)


async def pressure():
    from shared import direct_local as local, direct_media_http as http, direct_outputs as outputs
    from shared.runtime_config import validate_direct_slots
    from test_direct_media_adapters import adapter

    slots = validate_direct_slots()
    await admission_and_storage(local, slots)
    meters = {name: Meter() for name in slots}
    records = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
    await dns_pressure(http, meters['dns'], slots['dns'], records)
    network = meters['network']
    gate = asyncio.Event()
    closed = []

    class Stream:
        def __init__(self):
            self.transport = self

        def write(self, data):
            pass

        async def drain(self):
            pass

        def abort(self):
            closed.append(self)

        async def read(self, size):
            with network.entered():
                await gate.wait()
                return b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'

    async def open_stream(*args, **kwargs):
        stream = Stream()
        return stream, stream

    route = adapter('pixverse-v7').route
    transport = http.HTTPS(route, 'https://probe.invalid', 'fixture', monotonic()+10)

    def exchange():
        return transport.send(route, http.Request('GET', '/result'))

    with patch.object(socket, 'getaddrinfo', return_value=records), \
            patch.object(asyncio, 'open_connection', open_stream):
        calls = burst(exchange, BURST)
        cap = slots['network']
        try:
            await until(lambda: network.active == cap and sum(t.done() for t in calls) == BURST-cap)
            pending = next(t for t in calls if not t.done())
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            assert len(closed) == 1
            calls.append(asyncio.create_task(exchange()))
            await until(lambda: network.active == cap)
            await worker_pressure(local, meters, slots)
            await probe_pressure(outputs, meters['verify'], slots['verify'])
            assert network.active == cap and len(closed) == 1
        finally:
            gate.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
        assert sum(isinstance(r, OSError) for r in results) == BURST-cap
        assert results.count(http.Response(200, b'{}')) == cap and len(closed) == cap+1
    assert all(not meter.active for meter in meters.values())
    assert all(meters[name].count == WORK for name in ('sql', 'file', 'storage', 'verify'))
    return {name: meter.peak for name, meter in meters.items()}


def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.bind', 'socket.sendto'):
        raise AssertionError('real network disabled')


class PoolComparison(unittest.TestCase):
    def test_identical_load_under_default_and_nondivisible_shares(self):
        for custom in (False, True):
            with self.subTest(custom=custom):
                env = dict(PATH=os.defpath, PYTHONPATH=os.pathsep.join(('.', 'edit-worker', 'tests')),
                           XIAOBAI_CLUSTER_EXTERNAL_RECONCILE_SLOTS='3')
                if custom:
                    env['XIAOBAI_MEDIA_WORKER_COUNT'] = '3'
                    for kind, total in CUSTOM.items():
                        env['XIAOBAI_CLUSTER_DIRECT_' + kind.upper() + '_SLOTS'] = str(total)
                result = subprocess.run([sys.executable, '-B', __file__, '--worker'], cwd=ROOT,
                                        env=env, timeout=20, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])
                expected = {k: v//3 for k, v in CUSTOM.items()} if custom else DEFAULT
                self.assertEqual(json.loads(result.stdout), expected)


if __name__ == '__main__':
    if sys.argv[1:] == ['--worker']:
        sys.addaudithook(offline)
        with patch('pymysql.connect', side_effect=AssertionError('DB disabled')):
            print(json.dumps(asyncio.run(pressure())))
    else:
        unittest.main()
