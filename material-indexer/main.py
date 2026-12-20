import logging
import signal
from threading import Event, Thread

from shared.material_indexer import Indexer
from shared.runtime_config import validate


def archive_conversations(stopping):
    # Each replica claims individual SQL pages with SKIP LOCKED. Index builds
    # and Milvus failures cannot hold up deletion. Sleep after a bounded burst.
    from shared.conversation_deletion import process_one
    from shared.runtime_config import value
    while not stopping.is_set():
        for _ in range(16):
            if stopping.is_set():
                return
            if not Indexer.housekeeping('conversation_deletion', process_one):
                stopping.wait(value('LIBRARY_INDEX_POLL_SECONDS'))
                break
        else:
            stopping.wait(0.25)


def main():
    from shared.v4_schema import require_ready
    require_ready()
    validate();logging.basicConfig(level=logging.INFO)
    stopping=Event()
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda *_:stopping.set())
    from shared.admission_audit import run
    auditor = Thread(target=run, args=(stopping,), name='admission-audit', daemon=True)
    cleaner = Thread(target=archive_conversations, args=(stopping,), name='conversation-cleanup', daemon=True)
    auditor.start()
    cleaner.start()
    try:
        Indexer(stopping).run()
    finally:
        stopping.set()
        auditor.join(timeout=10)
        cleaner.join(timeout=10)


if __name__=='__main__':main()
