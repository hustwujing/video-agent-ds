"""One Redis subscriber per API process; MySQL remains the event journal."""
import asyncio
import os
from collections import defaultdict

from redis.asyncio import Redis
from redis.exceptions import RedisError

from .turn_ready import writer, warning


def channel():
    return os.getenv("XIAOBAI_REDIS_PREFIX", "xiaobai:") + "events"


def publish(conversations):
    url = os.getenv("XIAOBAI_REDIS_URL")
    if url and conversations:
        try:
            from .live_state import key
            with writer(url).pipeline(transaction=True) as pipe:
                for cid in conversations:
                    pipe.incr(key('version', cid))
                    pipe.expire(key('version', cid), 86400)
                    pipe.delete(key('state', cid))
                    pipe.publish(channel(), cid)
                pipe.execute()
        except (RedisError, ValueError) as error:
            warning("event_publish_failed", error)


class Broker:
    def __init__(self):
        self.waiters = defaultdict(set)
        self.task = None

    def subscribe(self, cid):
        event = asyncio.Event()
        self.waiters[cid].add(event)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.listen())
        return event

    def unsubscribe(self, cid, event):
        self.waiters[cid].discard(event)
        if not self.waiters[cid]:
            del self.waiters[cid]

    async def listen(self):
        url = os.getenv("XIAOBAI_REDIS_URL")
        if not url:
            return
        while True:
            try:
                async with Redis.from_url(url, decode_responses=True, socket_connect_timeout=1) as client:
                    async with client.pubsub() as sub:
                        await sub.subscribe(channel())
                        # Recover anything committed while the subscription was unavailable.
                        for events in self.waiters.values():
                            for event in events:
                                event.set()
                        async for message in sub.listen():
                            if message["type"] == "message":
                                for event in self.waiters.get(message["data"], ()):
                                    event.set()
            except (RedisError, ValueError) as error:
                warning("event_subscribe_failed", error)
                await asyncio.sleep(5)


broker = Broker()
