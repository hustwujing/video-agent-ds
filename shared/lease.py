from contextlib import contextmanager
from threading import Event, Thread

from .db import tx, LeaseLost
from .runtime_config import lease_settings


@contextmanager
def heartbeat(table, resource_id, lease):
    assert table in {"conversations", "media_jobs"}
    duration, interval = lease_settings(table)
    stop = Event()
    lost = Event()

    def renew():
        while not stop.wait(interval):
            try:
                with tx() as cur:
                    renewed = cur.execute(
                        f"UPDATE {table} SET lease_until=NOW(6)+INTERVAL %s SECOND "
                        "WHERE id=%s AND lease=%s AND lease_until>NOW(6)", (duration, resource_id, lease),
                    )
                if not renewed:
                    break
            except Exception:
                continue
        if not stop.is_set():
            lost.set()

    def check():
        if lost.is_set():
            raise LeaseLost()

    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield check
    finally:
        stop.set()
        thread.join()
