import logging
import signal
from threading import Event

from shared.material_indexer import Indexer
from shared.runtime_config import validate


def main():
    from shared.v4_schema import require_ready
    require_ready()
    validate();logging.basicConfig(level=logging.INFO)
    stopping=Event()
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda *_:stopping.set())
    Indexer(stopping).run()


if __name__=='__main__':main()
