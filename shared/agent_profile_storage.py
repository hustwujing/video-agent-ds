"""Bounded immutable prompt transfers outside SQL; no generated code or model calls."""
from pathlib import Path
import tempfile
from threading import BoundedSemaphore
from time import monotonic

from . import agent_policy, storyboard_storage
from .admission import Overloaded
from .objects import ObjectStore
from .runtime_config import OPTIONS, allocation, value
from .settings import DATA
from .storage_budget import require_space


_slots = BoundedSemaphore(allocation('CLUSTER_AGENT_PROFILE_TRANSFERS', 'API_INSTANCE_COUNT'))


def transfer(*, text=None, ref=None):
    if (text is None) == (ref is None):
        raise ValueError('Exactly one prompt text or reference is required')
    data = agent_policy.prompt_bytes(text) if text is not None else None
    # Lowering the creation limit must not make a retained original unreadable.
    maximum = value('AGENT_PROFILE_BYTES') if data is not None else OPTIONS['AGENT_PROFILE_BYTES'][2]
    if ref is not None and (type(ref.get('size')) is not int
            or not 0 < ref['size'] <= maximum):
        raise agent_policy.rejected('agent_profile_limit', '提示词原正文超过读取上限')
    if not _slots.acquire(blocking=False):
        raise Overloaded()
    try:
        deadline = monotonic() + value('AGENT_PROFILE_TRANSFER_SECONDS')
        require_space(DATA, 2 * maximum + 32768)
        with tempfile.TemporaryDirectory(prefix='agent-profile-', dir=DATA) as directory:
            path = Path(directory) / 'prompt.txt'
            if data is not None:
                path.write_bytes(data)
            result = storyboard_storage.run(ObjectStore.attachments(), 'put' if data is not None else 'get',
                path, ref=ref, deadline=deadline, purpose='agent_profile')
            if data is not None:
                return result
            if path.stat().st_size > maximum:
                raise agent_policy.rejected('agent_profile_limit', '提示词原正文超过读取上限')
            return path.read_text(encoding='utf-8')
    finally:
        _slots.release()
