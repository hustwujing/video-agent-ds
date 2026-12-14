"""Real MySQL race test; uses private accounts/conversations, no paid services."""
import os
from concurrent.futures import ThreadPoolExecutor
import asyncio
from unittest.mock import patch

from shared import db
from shared.admission import Overloaded
from shared.event_wakeup import Broker, publish


async def check_notifications():
    if not os.getenv("XIAOBAI_REDIS_URL"):
        raise RuntimeError("Redis URL required for notification regression")
    broker = Broker()
    wake = broker.subscribe("admission-test-notification")
    try:
        await asyncio.wait_for(wake.wait(), 3)  # subscription established
        wake.clear()
        await asyncio.to_thread(publish, {"admission-test-notification"})
        await asyncio.wait_for(wake.wait(), 3)
    finally:
        broker.unsubscribe("admission-test-notification", wake)
        broker.task.cancel()
        try:
            await broker.task
        except asyncio.CancelledError:
            pass
    print("PASS: Redis commit wakeup delivery")


def main():
    asyncio.run(check_notifications())
    owner = db.ident()
    cids = [db.ident() for _ in range(8)]
    with db.tx() as cur:
        cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')", (owner, 'admission-' + owner[:12]))
        for cid in cids:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until) VALUES (%s,%s,'admission test',%s,%s,NOW(6)+INTERVAL 1 HOUR)",
                        (cid, owner, cid, db.ident()))
        cur.execute("SELECT COUNT(*) AS n FROM turns WHERE status IN ('queued','running') "
                    "AND source IN ('user','studio','copy','approval','interaction')")
        limit = cur.fetchone()["n"] + 1

    def submit(index):
        cid, key = cids[index], "user:race%04d" % index
        try:
            with db.tx() as cur:
                cur.execute("SELECT id FROM conversations WHERE id=%s FOR UPDATE", (cid,))
                return db.enqueue(cur, cid, key, "user", {"text": "race test"})
        except Overloaded as error:
            return error.status

    try:
        with patch.dict(os.environ, {"XIAOBAI_QUEUE_DIALOGUE_LIMIT": str(limit), "XIAOBAI_QUEUE_OWNER_LIMIT": "100"}):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(submit, range(8)))
            assert results.count(503) == 7, results
            index = next(n for n, result in enumerate(results) if isinstance(result, str))
            assert submit(index) == results[index], "dedupe must bypass full queue"
        with patch.dict(os.environ, {"XIAOBAI_QUEUE_OWNER_LIMIT": "1"}):
            assert submit((index + 1) % 8) == 429
        print("PASS: concurrent bound, full-queue dedupe, personal quota")
    finally:
        with db.tx() as cur:
            for cid in cids:
                cur.execute("DELETE FROM conversation_events WHERE conversation_id=%s", (cid,))
                cur.execute("DELETE FROM turns WHERE conversation_id=%s", (cid,))
                cur.execute("DELETE FROM conversations WHERE id=%s", (cid,))
            cur.execute("DELETE FROM accounts WHERE id=%s", (owner,))


if __name__ == "__main__":
    main()
