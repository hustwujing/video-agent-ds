"""Immutable, byte-addressed screenplay pages; no full-session reads in the API."""
import base64
import hashlib
import json
from pathlib import Path
import tempfile
from threading import BoundedSemaphore
from time import monotonic

from . import db, storyboard_storage
from .admission import Overloaded
from .objects import ObjectStore
from .runtime_config import allocation, value
from .settings import DATA
from .storage_budget import require_space


INLINE_BYTES = 32768
PAGE_BYTES = 524288
PAGE_ROWS = 256
PACK_BYTES = 8388608
MAX_PAGES = 128
_slots = BoundedSemaphore(allocation('CLUSTER_SCRIPT_PAGE_TRANSFERS', 'API_INSTANCE_COUNT'))


def key(body):
    return base64.b64encode(hashlib.sha256(body).digest()).decode()


def fields(artifact):
    """Iterate every leaf in original order; never substitute a short summary."""
    visited = 0
    def walk(item, path):
        nonlocal visited
        visited += 1
        if visited > 65536 or len(path) > 12:
            raise ValueError('剧本展示结构超过分页上限')
        if isinstance(item, dict) and item:
            for name, child in item.items():
                yield from walk(child, [*path, name])
        elif isinstance(item, list) and item:
            for index, child in enumerate(item):
                yield from walk(child, [*path, index])
        else:
            row = {'path': path, 'value': item}
            if (len(path) == 5 and path[0] == 'scenes' and path[2] == 'dialogue_lines' and path[4] == 'text'):
                line = artifact['scenes'][path[1]]['dialogue_lines'][path[3]]
                row['line_id'] = line['line_id']
                row['line'] = {name: line[name] for name in ('slot_id', 'delivery') if name in line}
            yield row
    yield from walk(artifact, [])


def catalogue(artifact):
    doc = artifact['script_doc']
    return {'script_doc': {name: doc[name] for name in ('title', 'concept_direction') if name in doc},
        'enable_audio': doc.get('video_specs', {}).get('enable_audio', True),
        'highlight_count': len(doc.get('highlights', [])),
        'line_count': sum(len(scene.get('dialogue_lines', [])) for scene in artifact['scenes']),
        'characters': [{'slot_id': row['slot_id'], 'name': str(row.get('name', row['slot_id']))[:160]}
            for row in artifact.get('characters_bible', [])],
        'scenes': [{'scene_id': row.get('scene_id', ''), 'title': str(row.get('title') or row.get('scene_id', ''))[:160],
            'present_slot': next(iter(row.get('present_slots', [])), None), 'sound_mode': row.get('sound_mode')}
            for row in artifact['scenes']]}


def prepare(card, path):
    if len(db.encode(card).encode()) <= INLINE_BYTES:
        return card
    artifact = card['script_artifact']
    index = b''.join(hashlib.sha256(line['line_id'].encode()).digest()
        for scene in artifact['scenes'] for line in scene.get('dialogue_lines', []))
    if len(index) > 32768:
        raise ValueError('台词编号超过确认上限')
    output = {name: item for name, item in card.items() if name not in {'script_doc', 'script_artifact'}}
    output['script_doc'] = {'title': str(artifact['script_doc'].get('title', '创作剧本'))[:160]}
    output['script_line_keys'] = base64.b64encode(index).decode()
    pages = []; offset = 0; rows = []
    initial = {'catalog': catalogue(artifact)}
    page_bytes, page_rows = value('SCRIPT_PAGE_BYTES'), value('SCRIPT_PAGE_ROWS')
    pack_bytes, count_limit = value('SCRIPT_PREVIEW_BYTES'), value('SCRIPT_PAGE_COUNT_LIMIT')
    # Prefix and rows are encoded once each, then joined per page, avoiding
    # quadratic serialization of the complete accumulated manuscript.
    prefix = db.encode(initial).encode()[:-1] + b',"rows":['
    size = len(prefix) + 2
    with Path(path).open('wb') as stream:
        def flush():
            nonlocal offset, rows, prefix, size
            if not rows and not initial:
                return
            body = prefix + b','.join(rows) + b']}'
            if len(body) > page_bytes or offset + len(body) > pack_bytes or len(pages) >= count_limit:
                raise ValueError('剧本分页内容超过展示上限，原稿已保留')
            stream.write(body)
            pages.append([offset, len(body), key(body)])
            offset += len(body)
            rows = []; initial.clear(); prefix = b'{"rows":['; size = len(prefix) + 2
        for row in fields(artifact):
            body = db.encode(row).encode()
            if len(body) + len(b'{"rows":[]}') > page_bytes:
                raise ValueError('单个剧本字段超过分页展示上限')
            if size + len(body) + bool(rows) > page_bytes or len(rows) >= page_rows:
                flush()
            rows.append(body); size += len(body) + (len(rows) > 1)
        flush()
    output['script_pages'] = {'schema': 1, 'pages': pages}
    return output


def line_keys(content):
    raw = content.get('script_line_keys')
    if not isinstance(raw, str) or len(raw) > 43692:
        raise ValueError('原稿台词索引无效')
    try:
        data = base64.b64decode(raw, validate=True)
    except ValueError:
        raise ValueError('原稿台词索引无效') from None
    if len(data) % 32 or len(data) > 32768:
        raise ValueError('原稿台词索引无效')
    return {data[start:start + 32] for start in range(0, len(data), 32)}


def has_line(content, line_id):
    return hashlib.sha256(line_id.encode()).digest() in line_keys(content)


def range_for(manifest, index):
    if (not isinstance(manifest, dict) or manifest.get('schema') != 1
            or not isinstance(manifest.get('pages'), list) or not 1 <= len(manifest['pages']) <= MAX_PAGES
            or type(index) is not int or not 0 <= index < len(manifest['pages'])):
        raise ValueError('剧本页码无效')
    ref = manifest.get('object_ref')
    if (not isinstance(ref, dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= PACK_BYTES
            or len(db.encode(ref).encode()) > 16384):
        raise ValueError('剧本分页引用无效')
    page = manifest['pages'][index]
    if not isinstance(page, list) or len(page) != 3:
        raise ValueError('剧本分页范围无效')
    start, size, digest = page
    if (type(start) is not int or type(size) is not int or not 0 < size <= PAGE_BYTES
            or not 0 <= start < start + size <= ref['size'] or not isinstance(digest, str)):
        raise ValueError('剧本分页范围无效')
    try:
        if len(digest) != 44 or len(base64.b64decode(digest, validate=True)) != 32:
            raise ValueError()
    except ValueError:
        raise ValueError('剧本分页摘要无效') from None
    return ref, [start, start + size - 1], digest


def freeze(card, store, root, *, deadline, check=None):
    if len(db.encode(card).encode()) <= INLINE_BYTES:
        return card
    require_space(root, 2 * PACK_BYTES)
    with tempfile.TemporaryDirectory(prefix='script-pages-', dir=root) as folder:
        path = Path(folder) / 'pages.jsonl'
        result = prepare(card, path)
        if 'script_pages' in result:
            ref = storyboard_storage.run(store, 'put', path, deadline=deadline, check=check, purpose='script_writer')
            result['script_pages']['object_ref'] = ref
        return result


def read(manifest, index, *, store=None):
    ref, byte_range, digest = range_for(manifest, index)
    if not _slots.acquire(blocking=False):
        raise Overloaded()
    try:
        deadline = monotonic() + value('SCRIPT_WRITER_STORAGE_SECONDS')
        require_space(DATA, 2 * PAGE_BYTES + 32768)
        with tempfile.TemporaryDirectory(prefix='script-page-', dir=DATA) as folder:
            path = Path(folder) / 'page.json'
            storyboard_storage.run(store or ObjectStore.attachments(), 'get', path, ref=ref,
                byte_range=byte_range, deadline=deadline, purpose='script_writer')
            if path.stat().st_size != byte_range[1] - byte_range[0] + 1:
                raise ValueError('剧本页面长度不一致')
            body = path.read_bytes()
            if key(body) != digest:
                raise ValueError('剧本页面校验失败')
            page = json.loads(body)
            if not isinstance(page, dict) or not isinstance(page.get('rows'), list) or len(page['rows']) > PAGE_ROWS:
                raise ValueError('剧本页面格式无效')
            return {**page, 'index': index, 'count': len(manifest['pages'])}
    finally:
        _slots.release()
