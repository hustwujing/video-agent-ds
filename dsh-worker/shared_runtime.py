"""One supervised native process, with independent per-turn session lifecycles."""
import json
from pathlib import Path
import shutil
import threading
import uuid
import importlib.metadata
import os
import math

from runtime import Runtime
from shared import telemetry as obs
from shared.runtime_config import value, allocation
from shared.settings import ROOT


class Pool(Runtime):
    def __init__(self, directory, socket_path):
        if not os.getenv('DEEPSEEK_BASE_URL'):
            raise RuntimeError('Shared runtime requires explicit DEEPSEEK_BASE_URL for session-aware model handoff')
        for package in ('deepseek-harness-sdk', 'deepseek-harness-runtime-bin'):
            if importlib.metadata.version(package) != '0.2.1rc2':
                raise RuntimeError('Shared lifecycle extension requires SDK/runtime 0.2.1rc2')
        super().__init__(directory, socket_path)
        from tools import SCHEMAS
        schemas = directory / 'tools.json'
        schemas.write_text(json.dumps(SCHEMAS))
        self.patch.write_text(json.dumps([
            *({'id':name,'disabled':True} for name in
              ('persistent-bash','persistent-pwsh','tool-fs','tool-working-directory','mcp-resources')),
            {'insert':[{'id':'xiaobai-lifecycle','name':str(ROOT/'dsh-worker/lifecycle.mjs'),
                        'config':{'schemas':str(schemas),'socket':str(socket_path)}}]},
        ]))
        self.lock = threading.RLock()
        self.generation = 0
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.thread = None
        self.handoffs = {}

    def should_yield(self, sid):
        with self.lock:
            callback = self.handoffs.get(sid)
        return bool(callback and callback())

    def ensure(self):
        with self.lock:
            process = self.harness.client._proc if self.harness else None
            if process and process.poll() is None and self.ready.is_set():
                return self.harness, self.generation
            # Only an exited process or service shutdown releases the shared runtime.
            self.ready.clear()
            super().stop()
            self.generation += 1
            super().start(session_route=self.should_yield)
            try:
                self.harness.start()
                caps = self.harness.client._request_raw('xiaobai/capabilities', timeout_seconds=10)
                if caps.get('version') != 1 or not caps.get('close') or not caps.get('cancel'):
                    raise RuntimeError('Native session lifecycle extension unavailable')
            except BaseException:
                super().stop()
                raise
            obs.event('dsh.shared.ready', pid=self.harness.client._proc.pid, generation=self.generation)
            self.ready.set()
            return self.harness, self.generation

    def start_supervisor(self):
        def watch():
            delay = value('DSH_SUPERVISOR_SECONDS')
            while not self.stopping.is_set():
                try:
                    self.ensure()
                    delay = value('DSH_SUPERVISOR_SECONDS')
                except Exception as error:
                    obs.event('dsh.shared.restart_failed', error_type=type(error).__name__)
                    delay = min(value('DSH_RESTART_MAX_SECONDS'), max(delay * 2, 1))
                self.stopping.wait(delay)
        self.thread = threading.Thread(target=watch, name='dsh-supervisor', daemon=True)
        self.thread.start()

    def turn(self, conversation):
        return Turn(self, conversation['session_id'])

    def close(self):
        self.stopping.set()
        self.ready.clear()
        if self.thread:
            self.thread.join(timeout=40)
        with self.lock:
            super().close()


class Turn:
    def __init__(self, pool, sid):
        self.pool, self.sid = pool, sid
        self.directory = pool.directory / ('turn-' + uuid.uuid4().hex)
        self.directory.mkdir(mode=0o700)
        self.workspace = self.directory / 'workspace'
        self.workspace.mkdir(mode=0o700)
        self.harness = None
        self.generation = None
        self.released = False
        self.on_close = None

    def session(self, sid, manifest, store, *, should_yield=None):
        if sid != self.sid:
            raise ValueError('Session identity mismatch')
        self.harness, self.generation = self.pool.ensure()
        with self.pool.lock:
            if should_yield:
                self.pool.handoffs[sid] = should_yield
        if manifest:
            store.hydrate({self.pool.session_path(sid,name):ref for name,ref in manifest.items()}, self.pool.home)
            session = self.harness.resume_session(sid)
        else:
            session = self.harness.start_session(sid)
        session.set_working_directory(str(self.workspace))
        return session

    def alive(self):
        return (self.harness is not None and self.pool.harness is self.harness
                and self.pool.generation == self.generation
                and self.harness.client._proc is not None and self.harness.client._proc.poll() is None)

    def interrupt(self, force=False):
        if self.alive() and not self.released:
            self.harness.client._request_raw('xiaobai/session/cancel', {'sessionId':self.sid},
                                            timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))

    def stop(self):
        if not self.released and self.alive():
            self.harness.client._request_raw('xiaobai/session/close', {'sessionId':self.sid},
                                            timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
        self.released = True

    def checkpoint(self, sid, store):
        if not self.alive() or not self.released:
            raise RuntimeError('Cannot checkpoint an active or lost session')
        return self.pool.checkpoint(sid, store)

    def close(self):
        try:
            self.stop()
            with self.pool.lock:
                self.pool.handoffs.pop(self.sid, None)
            if self.directory.is_dir():
                shutil.rmtree(self.directory)
            if self.alive():
                session_path = self.pool.home / self.pool.session_path(self.sid, 'session.v4.jsonl')
                if session_path.parent.is_dir():
                    shutil.rmtree(session_path.parent)
        finally:
            callback, self.on_close = self.on_close, None
            if callback:
                callback()


class Group:
    """Identical workers derive their process count from one cluster budget."""
    def __init__(self, directory, socket_path):
        count = allocation('CLUSTER_DSH_HARNESS_COUNT', 'DSH_WORKER_COUNT')
        if count < 1:
            raise ValueError('Cluster Harness count must be at least the director worker count')
        capacity = allocation('CLUSTER_DIRECTOR_CONCURRENCY', 'DSH_WORKER_COUNT')
        self.capacity = capacity
        self.limit = math.ceil(capacity / count)
        self.lock = threading.Lock()
        self.pools = []
        self.active = [0] * count
        for i in range(count):
            home = directory / ('harness-' + str(i))
            home.mkdir(mode=0o700)
            self.pools.append(Pool(home, socket_path))
        obs.event('dsh.worker.capacity', native_processes=count, conversation_slots=capacity,
                  sessions_per_native_process=self.limit)

    def start_supervisor(self):
        for pool in self.pools:
            pool.start_supervisor()

    def available(self):
        with self.lock:
            return sum(self.active) < self.capacity and any(pool.ready.is_set() and self.active[i] < self.limit for i,pool in enumerate(self.pools))

    def turn(self, conversation):
        with self.lock:
            if sum(self.active) >= self.capacity:
                raise RuntimeError('Worker conversation capacity is full')
            candidates = [i for i in range(len(self.pools)) if self.active[i] < self.limit]
            if not candidates:
                raise RuntimeError('No native session slots available')
            i = min(candidates, key=lambda n:(not self.pools[n].ready.is_set(), self.active[n], n))
            turn = self.pools[i].turn(conversation)
            self.active[i] += 1
        def release():
            with self.lock:
                self.active[i] -= 1
        turn.on_close = release
        return turn

    def close(self):
        for pool in self.pools:
            pool.close()
