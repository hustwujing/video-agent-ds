import logging
import signal
from threading import Event, Thread

from shared.material_indexer import Indexer
from shared.runtime_config import validate


def main():
    from shared.v4_schema import require_ready
    require_ready()
    validate();logging.basicConfig(level=logging.INFO)
    stopping=Event()
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda *_:stopping.set())
    from shared.admission_audit import run
    auditor = Thread(target=run, args=(stopping,), name='admission-audit', daemon=True)
    auditor.start()
    try:
        Indexer(stopping).run()
    finally:
        stopping.set()
        auditor.join(timeout=10)


if __name__=='__main__':main()
