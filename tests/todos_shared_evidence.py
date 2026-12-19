"""Preserve transaction overlap while recording real calls from sibling threads."""
from threading import RLock

from scripts.real_machine_hooks import DirectToolEvidence


class ConcurrentEvidence(DirectToolEvidence):
    def __init__(self, *args):
        super().__init__(*args)
        self.lock = RLock()

    def _emit(self, event, **fields):
        # Only serialize the evidence line, never the transaction under observation.
        with self.lock:
            return super()._emit(event, **fields)
