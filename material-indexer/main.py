import logging
import signal
from threading import Event

from shared.material_indexer import Indexer
from shared.runtime_config import validate


def main():
    validate();logging.basicConfig(level=logging.INFO)
    stopping=Event()
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda *_:stopping.set())
    Indexer(stopping).run()


if __name__=='__main__':main()
