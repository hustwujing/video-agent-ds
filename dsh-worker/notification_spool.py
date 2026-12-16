"""Bound SDK notification backlogs without blocking its shared RPC reader on SQL."""
import pickle
import queue
import struct
import tempfile
import threading
import time
import types
import uuid
import weakref

from deepseek_harness.client import NotificationSubscription
from shared.runtime_config import value


class SpoolOverflow(RuntimeError):
    pass


class NotificationSpool:
    """A bounded disk ring. Only one serialized event is resident per operation.

    Pickles originate only from this process and an anonymous private file; no
    user supplied pickle or reusable filesystem path is ever deserialized.
    """
    def __init__(self, directory, capacity, event_limit):
        self.capacity, self.event_limit = capacity, event_limit
        self.file = tempfile.TemporaryFile(dir=directory)
        self.condition = threading.Condition()
        self.read_offset = self.write_offset = self.used = self.count = 0
        self.error = None
        self.error_delivered = False
        self.closed = False

    def _write(self, raw):
        first = min(len(raw), self.capacity - self.write_offset)
        self.file.seek(self.write_offset)
        self.file.write(raw[:first])
        if first < len(raw):
            self.file.seek(0)
            self.file.write(raw[first:])
        self.write_offset = (self.write_offset + len(raw)) % self.capacity

    def _read(self, size):
        first = min(size, self.capacity - self.read_offset)
        self.file.seek(self.read_offset)
        raw = self.file.read(first)
        if first < size:
            self.file.seek(0)
            raw += self.file.read(size-first)
        if len(raw) != size:
            raise OSError('Incomplete notification spool record')
        self.read_offset = (self.read_offset + size) % self.capacity
        return raw

    def put(self, item, block=True, timeout=None):
        with self.condition:
            if self.closed or self.error is not None:
                return
            try:
                raw = pickle.dumps(item, protocol=5)
                if len(raw) > self.event_limit or len(raw)+8 > self.capacity-self.used:
                    raise SpoolOverflow('Director notification backlog exceeds its byte budget')
                self._write(struct.pack('!Q', len(raw)))
                self._write(raw)
                self.used += len(raw)+8
                self.count += 1
            except Exception as error:
                # Reader remains free to receive cancellation/close responses.
                # Consumer fails explicitly; no paid request is replayed.
                self.error = SpoolOverflow(type(error).__name__ + ': notification spool unavailable')
            self.condition.notify_all()

    def get(self, block=True, timeout=None):
        deadline = None if timeout is None else time.monotonic()+timeout
        with self.condition:
            while True:
                if self.closed:
                    if not block:raise queue.Empty
                    return RuntimeError('Notification subscription closed')
                if self.error is not None:
                    if self.error_delivered and not block:
                        raise queue.Empty
                    self.error_delivered = True
                    return self.error
                if self.count:
                    try:
                        size = struct.unpack('!Q', self._read(8))[0]
                        if size > self.event_limit or size+8 > self.used:
                            raise OSError('Invalid notification spool record')
                        item = pickle.loads(self._read(size))
                        self.used -= size+8
                        self.count -= 1
                        if not self.count:
                            self.file.truncate(0)
                            self.read_offset = self.write_offset = 0
                        return item
                    except Exception:
                        self.error = SpoolOverflow('Cannot read notification spool')
                        continue
                remaining = None if deadline is None else deadline-time.monotonic()
                if not block or (remaining is not None and remaining <= 0):
                    raise queue.Empty
                self.condition.wait(remaining)

    def get_nowait(self):
        return self.get(block=False)

    def qsize(self):
        with self.condition:
            return self.count

    def close(self):
        with self.condition:
            self.closed = True
            self.count = self.used = 0
            self.file.close()
            self.condition.notify_all()


class SpoolSubscription(NotificationSubscription):
    def close(self):
        try:
            super().close()
        finally:
            self._notifications.close()


def install(client, directory):
    """Install before start on the pinned SDK instance, not the shared package."""
    queues = weakref.WeakSet()

    def new_queue():
        result = NotificationSpool(directory, value('DSH_NOTIFICATION_SPOOL_BYTES'),
                                   value('DSH_NOTIFICATION_EVENT_BYTES'))
        queues.add(result)
        return result

    def subscribe(instance, notification_filter=None):
        identity = str(uuid.uuid4())
        notifications = new_queue()
        with instance._lock:
            instance._notification_subscribers[identity] = (notifications, notification_filter)
        return SpoolSubscription(instance, identity, notifications)

    original_close = client.close

    def close(instance):
        try:
            original_close()
        finally:
            for notifications in list(queues):
                notifications.close()

    client._notifications = new_queue()
    client.subscribe_notifications = types.MethodType(subscribe, client)
    client.close = types.MethodType(close, client)
