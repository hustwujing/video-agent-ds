"""Freeze verified card media into durable object references outside SQL locks."""
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

from . import db
from .library_paths import current, resolve_material_file
from .objects import REPOSITORY, WORKSPACE
from .workspace import require_file


MAX_PREVIEW_BYTES = 64 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif'}
VIDEO_TYPES = {'video/mp4', 'video/webm', 'video/quicktime'}


def _object(path, manifest, store, kind):
    if not isinstance(path, str) or len(path) > 2048:
        return None
    if path.startswith(WORKSPACE + '/'):
        key = require_file(manifest, path[len(WORKSPACE) + 1:])
        ref = manifest[key]
        local = None
    elif path.startswith(REPOSITORY + '/templates/'):
        key = path[len(REPOSITORY + '/templates/'):]
        local = resolve_material_file(key, view=current())
        if local.stat().st_size > MAX_PREVIEW_BYTES:
            raise ValueError('卡片素材过大，请使用预览版本')
    else:
        raise ValueError('卡片素材必须属于当前对话或已绑定的素材版本')
    media_type = mimetypes.guess_type(key)[0]
    if media_type not in (IMAGE_TYPES if kind == 'image' else VIDEO_TYPES):
        raise ValueError('卡片媒体类型不匹配')
    if local is not None:
        ref = store.put(local)
    if ref.get('size', MAX_PREVIEW_BYTES + 1) > MAX_PREVIEW_BYTES:
        raise ValueError('卡片素材过大，请使用预览版本')
    return {'kind': kind, 'media_type': media_type, 'name': Path(key).name, 'object_ref': ref}


def _official_image(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.endswith('.hdslb.com') or
            parsed.username or parsed.password or parsed.port not in {None, 443}):
        return None
    return {'kind': 'image', 'url': url}


def freeze(raw, spec, manifest, store):
    """raw comes only from gate-resolve, never from model request fields."""
    result = {}
    modality = spec['media_modality']
    if not isinstance(raw, dict) or len(raw) > 12:
        raise ValueError('素材解析结果无效')
    for option in spec['options']:
        source = raw.get(option['id'])
        if not isinstance(source, dict):
            raise ValueError('卡片素材解析失败')
        image = _object(source['image'], manifest, store, 'image') if source.get('image') else _official_image(source.get('image_url'))
        video = _object(source['video'], manifest, store, 'video') if modality == 'video' and source.get('video') else None
        media = [value for value in (image, video) if value]
        # Discovered videos may only have a cover and an original-source link.
        # Present that explicitly, never pass an expiring provider stream URL.
        if modality == 'video' and not video:
            link = source.get('source_url')
            parsed = urlsplit(link) if isinstance(link, str) and len(link) <= 2048 else None
            if parsed and parsed.scheme == 'https' and not parsed.username and not parsed.password and (
                    parsed.hostname in {'www.bilibili.com','bilibili.com','www.douyin.com','www.xiaohongshu.com','b23.tv','xhslink.com'}):
                media.append({'kind': 'source', 'url': link})
        if not media or modality == 'image' and not image:
            raise ValueError('这个选项没有可展示的预览，请使用文本卡片或补齐素材')
        result[option['id']] = {'media': media}
    return result


def assets(cur, cid, tokens):
    """One bounded ownership lookup for all direct user attachment options."""
    ids = list(dict.fromkeys(token.split(':', 1)[1] for token in tokens))
    if not ids:
        return {}
    if len(ids) > 12 or any(len(value) != 32 or any(char not in '0123456789abcdef' for char in value) for value in ids):
        raise ValueError('附件令牌无效')
    cur.execute('SELECT id,name,media_type,object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 '
                'AND id IN (' + ','.join(['%s'] * len(ids)) + ') LIMIT 12', (cid, *ids))
    rows = cur.fetchall()
    if {row['id'] for row in rows} != set(ids):
        raise ValueError('附件不属于当前对话或已删除')
    result = {}
    for row in rows:
        kind = 'image' if row['media_type'] in IMAGE_TYPES else 'video' if row['media_type'] in VIDEO_TYPES else None
        ref = db.decode(row['object_ref'])
        if not kind or ref['size'] > MAX_PREVIEW_BYTES:
            raise ValueError('该附件不适合作为图片或视频预览；可使用自定义附件提交任意文件')
        result['asset:' + row['id']] = {'media': [{'kind': kind, 'media_type': row['media_type'], 'name': row['name'], 'object_ref': ref}]}
    return result
