"""Single-flight, single-encoder cache. SQL binds immutable objects to collections."""
from pathlib import Path
import re
import tempfile
from threading import Lock
from time import monotonic

from . import db
from .catalog_encoder import Encoder
from .objects import ObjectStore
from .runtime_config import value
from .settings import DATA
from .storyboard_storage import run as transfer

_lock = Lock()
_cached = None
_failed_until = 0.


def _digest(value):
    return type(value) is str and re.fullmatch('[0-9a-f]{64}', value)


def get(collection, *, deadline):
    global _cached, _failed_until
    cached = _cached
    if cached is not None and cached[0] == collection:
        return cached[1]
    remaining = deadline-monotonic()
    if remaining <= 0 or not _lock.acquire(timeout=min(.05, remaining)):
        raise RuntimeError('Material encoder is loading; retry within normal search admission')
    try:
        if _cached is not None and _cached[0] == collection:
            return _cached[1]
        if monotonic() < _failed_until:
            raise RuntimeError('Material encoder recovery is backing off')
        try:
            with db.tx() as cur:
                cur.execute('SELECT CASE WHEN OCTET_LENGTH(encoder_ref)<=16384 THEN encoder_ref END AS encoder_ref '
                            'FROM material_search_index_builds '
                            'WHERE collection_name=%s AND is_deleted=0 LIMIT 1', (collection,))
                row = cur.fetchone()
            ref = db.decode(row['encoder_ref']) if row else None
            if (type(ref) is not dict or ref.keys() - {'sha256', 'size', 'dense_profile'}
                    or not _digest(ref.get('sha256'))
                    or ('dense_profile' in ref and not _digest(ref['dense_profile']))
                    or type(ref.get('size')) is not int or not 0 < ref['size'] <= value('LIBRARY_SEMANTIC_MODEL_BYTES')):
                raise RuntimeError('Material index lacks its frozen encoder')
            with tempfile.TemporaryDirectory(prefix='catalog-encoder-', dir=DATA/'tmp') as folder:
                path = Path(folder) / 'model.json'
                identity = {'sha256': ref['sha256'], 'size': ref['size']}
                transfer(ObjectStore(), 'get', path, ref=identity, deadline=deadline, purpose='catalog_encoder')
                with path.open('rb') as stream:
                    raw = stream.read(value('LIBRARY_SEMANTIC_MODEL_BYTES')+1)
                encoder = Encoder.from_bytes(raw)
                encoder.dense_profile = ref.get('dense_profile')
            _cached = (collection, encoder)
            _failed_until = 0.
            return encoder
        except BaseException:
            _failed_until = monotonic()+value('LIBRARY_SEARCH_STATE_CACHE_SECONDS')
            raise
    finally:
        _lock.release()


def reset():
    global _cached, _failed_until
    with _lock:
        _cached = None
        _failed_until = 0.
