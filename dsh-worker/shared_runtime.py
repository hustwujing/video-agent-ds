"""One supervised native process, with independent per-turn session lifecycles."""
from shared.error_diagnostics import exception_details
import json
from pathlib import Path
import shutil
import threading
import uuid
import importlib.metadata
import os
import math
import queue
import re
import weakref

from runtime import Runtime
from notification_spool import install as install_notification_spool
from shared import telemetry as obs
from shared.runtime_config import value, allocation
from shared.settings import ROOT


class Pool(Runtime):
    def __init__(self, directory, socket_path):
        if not os.getenv('DEEPSEEK_BASE_URL'):
            raise RuntimeError('Shared runtime requires explicit DEEPSEEK_BASE_URL for session-aware model handoff')
        for package in ('deepseek-harness-sdk', 'deepseek-harness-runtime-bin'):
            if importlib.metadata.version(package) != '0.2.3a3':
                raise RuntimeError('Shared lifecycle extension requires SDK/runtime 0.2.3a3')
        super().__init__(directory, socket_path)
        from tools import SCHEMAS
        schemas = directory / 'tools.json'
        schemas.write_text(json.dumps(SCHEMAS))
        self.patch.write_text(json.dumps([
            *({'id':name,'disabled':True} for name in
              ('persistent-bash','persistent-pwsh','tool-fs','tool-working-directory','mcp-resources')),
            {'insert':[{'id':'xiaobai-lifecycle','name':str(ROOT/'dsh-worker/lifecycle.mjs'),
                        'config':{'schemas':str(schemas),'socket':str(socket_path),
                                  'toolTimeoutSeconds':value('DSH_TOOL_TIMEOUT_SECONDS'),
                                  'inboxLimit':value('QUEUE_OWNER_LIMIT'),
                                  'inboxMaxBytes':value('MAX_MESSAGE_CHARS') * 4 + 131072}}]},
        ]))
        self.lock = threading.RLock()
        self.generation = 0
        self.stopping = threading.Event()
        self.ready = threading.Event()
        self.thread = None
        self.handoffs = {}
        self.memories = {}
        self.owners = {}
        self.quarantined = {}
        self.blocked = threading.Event()
        self.session_locks = weakref.WeakValueDictionary()

    def should_yield(self, sid, lease, input_id=None):
        with self.lock:
            callback = self.handoffs.get((sid, lease))
        if callback is None:
            return None
        try:
            return bool(callback(input_id) if input_id else callback())
        except ValueError:
            # Unknown input identity is a stale route, never permission to call
            # a model using a different user's input/tool context.
            return None

    def ensure(self):
        with self.lock:
            process = self.harness.client._proc if self.harness else None
            if process and process.poll() is None and self.ready.is_set():
                return self.harness, self.generation
            # Only an exited process or service shutdown releases the shared runtime.
            self.ready.clear()
            super().stop()
            self.generation += 1
            super().start(session_route=self.should_yield, session_memory=self.context_memory)
            try:
                install_notification_spool(self.harness.client,self.directory)
                self.harness.start()
                caps = self.harness.client._request_raw('xiaobai/capabilities', timeout_seconds=10)
                if caps.get('version') != 1 or not all(caps.get(key) for key in ('close', 'cancel', 'append', 'seal')):
                    raise RuntimeError('Native session lifecycle extension unavailable')
                if caps.get('toolTimeoutSeconds') != value('DSH_TOOL_TIMEOUT_SECONDS'):
                    raise RuntimeError('Native tool timeout does not match worker configuration')
            except BaseException:
                super().stop()
                raise
            obs.event('dsh.shared.ready', pid=self.harness.client._proc.pid, generation=self.generation,
                      tool_timeout_seconds=caps['toolTimeoutSeconds'])
            self.ready.set()
            return self.harness, self.generation

    def context_memory(self, sid, lease, input_id=None, *, deadline=None):
        with self.lock:
            if (sid, lease) not in self.handoffs:
                raise ValueError('Stale director context route')
            callback = self.memories.get((sid, lease))
        return callback(input_id, deadline=deadline) if callback else ''

    def reap_sessions(self):
        # At most one uncertain close per supervisor tick. Keep only identity,
        # paths and capacity callback; never retain Turn, Tools or manifests.
        with self.lock:
            entry=next(iter(self.quarantined.items()),None)
        if entry is None:return
        key,record=entry
        sid,lease,generation=key
        session_lock,directory,callback=record
        with session_lock:
            with self.lock:
                harness=self.harness
                alive=(generation==self.generation and harness is not None
                       and harness.client._proc is not None and harness.client._proc.poll() is None)
            stale=False
            if alive:
                result=harness.client._request_raw('xiaobai/session/close',{'sessionId':sid,'lease':lease},
                                                  timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
                if result.get('status') not in {'closed','stale'}:
                    raise RuntimeError('Native session close was not confirmed')
                stale=result.get('status')=='stale'
            with self.lock:
                owns_files=sid not in self.owners or self.owners[sid]==lease
                if alive and owns_files and not stale:
                    shutil.rmtree((self.home/self.session_path(sid,'session.v4.jsonl')).parent,ignore_errors=True)
                if self.quarantined.pop(key,None) is None:return
                if not self.quarantined:self.blocked.clear()
            shutil.rmtree(directory,ignore_errors=True)
        if callback:callback()
        obs.event('dsh.session.close_reconciled',generation=generation,process_exited=not alive)

    def start_supervisor(self):
        def watch():
            delay = value('DSH_SUPERVISOR_SECONDS')
            while not self.stopping.is_set():
                try:
                    harness, _ = self.ensure()
                    # Session.run owns its filtered subscriptions. Unmatched
                    # initialization/disposal notifications otherwise accumulate
                    # forever in the SDK's unused global notification queue.
                    while True:
                        try:
                            harness.client._notifications.get_nowait()
                        except queue.Empty:
                            break
                    self.reap_sessions()
                    delay = value('DSH_SUPERVISOR_SECONDS')
                except Exception as error:
                    obs.event('dsh.shared.restart_failed', error_type=type(error).__name__, **exception_details(error))
                    delay = min(value('DSH_RESTART_MAX_SECONDS'), max(delay * 2, 1))
                self.stopping.wait(delay)
        self.thread = threading.Thread(target=watch, name='dsh-supervisor', daemon=True)
        self.thread.start()

    def turn(self, conversation):
        return Turn(self, conversation['session_id'], conversation.get('lease'))

    def close(self):
        self.stopping.set()
        self.ready.clear()
        if self.thread:
            self.thread.join(timeout=40)
        with self.lock:
            super().close()
        while self.quarantined:
            self.reap_sessions()


class Turn:
    def __init__(self, pool, sid, lease=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', sid):
            raise ValueError('Invalid session identity')
        self.pool, self.sid = pool, sid
        self.route_token = lease or uuid.uuid4().hex
        with pool.lock:
            self.session_lock = pool.session_locks.get(sid)
            if self.session_lock is None:
                self.session_lock = threading.RLock()
                pool.session_locks[sid] = self.session_lock
        self.directory = pool.directory / ('turn-' + uuid.uuid4().hex)
        self.directory.mkdir(mode=0o700)
        self.workspace = self.directory / 'workspace'
        self.workspace.mkdir(mode=0o700)
        self.harness = None
        self.generation = None
        self.released = False
        self.on_close = None
        self.closed = False
        self.inbox_lock = threading.RLock()

    def session(self, sid, manifest, store, *, should_yield=None, input_id=None, context_memory=None):
        if sid != self.sid:
            raise ValueError('Session identity mismatch')
        self.harness, self.generation = self.pool.ensure()
        with self.session_lock:
            self.harness.client._request_raw('xiaobai/session/close', {'sessionId':sid},
                                            timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
            native_root = (self.pool.home / self.pool.session_path(sid,'session.v4.jsonl')).parent
            if native_root.is_dir():
                shutil.rmtree(native_root)
            with self.pool.lock:
                self.pool.owners[sid] = self.route_token
                self.pool.handoffs[sid,self.route_token] = should_yield or (lambda *args:False)
                if context_memory is not None:
                    self.pool.memories[sid,self.route_token] = context_memory
            if manifest:
                store.hydrate({self.pool.session_path(sid,name):ref for name,ref in manifest.items()}, self.pool.home)
                session = self.harness.resume_session(sid)
            else:
                session = self.harness.start_session(sid)
            self.harness.client._request_raw('xiaobai/session/bind', {'sessionId':sid,'lease':self.route_token,'inputId':input_id},
                                            timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
            session.set_working_directory(str(self.workspace))
        return session

    def append(self, message_id, text):
        with self.inbox_lock:
            if self.released or not self.alive():
                return {'status': 'closed'}
            return self.harness.client._request_raw('xiaobai/session/append', {
                'sessionId': self.sid, 'lease': self.route_token, 'messageId': message_id, 'text': text,
            }, timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))

    def seal(self):
        with self.inbox_lock:
            result = self.harness.client._request_raw('xiaobai/session/seal', {
                'sessionId': self.sid, 'lease': self.route_token,
            }, timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
            if result.get('status') not in {'sealed', 'busy'}:
                raise RuntimeError('Native inbox ownership or session lost')
            return result['status'] == 'sealed'

    def alive(self):
        return (self.harness is not None and self.pool.harness is self.harness
                and self.pool.generation == self.generation
                and self.harness.client._proc is not None and self.harness.client._proc.poll() is None)

    def interrupt(self, force=False):
        if self.alive() and not self.released:
            self.harness.client._request_raw('xiaobai/session/cancel', {'sessionId':self.sid,'lease':self.route_token},
                                            timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))

    def stop(self):
        if not self.released and self.alive():
            result = self.harness.client._request_raw('xiaobai/session/close', {'sessionId':self.sid,'lease':self.route_token},
                                                     timeout_seconds=value('DSH_SESSION_CLOSE_SECONDS'))
            if result.get('status') != 'closed':
                raise RuntimeError('Native session close was not confirmed')
        self.released = True

    def checkpoint(self, sid, store):
        if not self.alive() or not self.released:
            raise RuntimeError('Cannot checkpoint an active or lost session')
        with self.session_lock:
            if self.pool.owners.get(sid) != self.route_token:
                raise RuntimeError('Session ownership changed')
            native_root = (self.pool.home / self.pool.session_path(sid,'session.v4.jsonl')).parent
            snapshot = self.directory / 'checkpoint'
            shutil.copytree(native_root, snapshot, ignore=shutil.ignore_patterns('session.lock'))
        return Runtime.snapshot(snapshot, store)

    def close(self):
        with self.session_lock:
            if self.closed:return
            self.closed=True
            callback,self.on_close=self.on_close,None
            confirmed=False
            try:
                self.stop()
                confirmed=True
            finally:
                with self.pool.lock:
                    self.pool.handoffs.pop((self.sid,self.route_token),None)
                    self.pool.memories.pop((self.sid,self.route_token),None)
                    owns_files=self.pool.owners.get(self.sid)==self.route_token
                    if owns_files:self.pool.owners.pop(self.sid,None)
                    if not confirmed:
                        self.pool.blocked.set()
                        self.pool.quarantined[self.sid,self.route_token,self.generation]=(self.session_lock,self.directory,callback)
                if confirmed:
                    try:
                        if owns_files and self.alive():
                            path=self.pool.home/self.pool.session_path(self.sid,'session.v4.jsonl')
                            shutil.rmtree(path.parent,ignore_errors=True)
                        shutil.rmtree(self.directory,ignore_errors=True)
                    finally:
                        if callback:callback()
                else:
                    obs.event('dsh.session.close_unconfirmed',generation=self.generation)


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
            return sum(self.active) < self.capacity and any(pool.ready.is_set() and not pool.blocked.is_set() and self.active[i] < self.limit for i,pool in enumerate(self.pools))

    def turn(self, conversation):
        with self.lock:
            if sum(self.active) >= self.capacity:
                raise RuntimeError('Worker conversation capacity is full')
            candidates = [i for i in range(len(self.pools)) if self.active[i] < self.limit and self.pools[i].ready.is_set() and not self.pools[i].blocked.is_set()]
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
