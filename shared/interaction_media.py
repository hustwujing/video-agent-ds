"""Freeze verified card media into durable object references outside SQL locks."""
import json
import mimetypes
import os
import re
import subprocess
import sys
from time import monotonic
from pathlib import Path
from urllib.parse import urlsplit

from . import db, process, telemetry as obs
from .error_diagnostics import boundary_detail
from .errors import Failure, OperationError
from .runtime_config import value
from .library_paths import current, resolve_material_file
from .objects import REPOSITORY, WORKSPACE
from .workspace import require_file


MAX_PREVIEW_BYTES = 64 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/avif'}
VIDEO_TYPES = {'video/mp4', 'video/webm', 'video/quicktime'}
AUDIO_TYPES = {'audio/wav', 'audio/x-wav', 'audio/mpeg', 'audio/mp4', 'audio/ogg', 'audio/flac'}


def _put(path, store, *, deadline, check, byte_limit):
    if check: check()
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError('卡片素材准备超过本次处理期限')
    request = {'path': str(path), 'local': str(store.local), 'profile': store.profile,
               'prefix': store.prefix, 'parent_pid': os.getpid(), 'byte_limit': byte_limit}
    try:
        result = process.run([sys.executable, '-m', 'shared.interaction_media_upload', json.dumps(request)],
            timeout=remaining, check=check, on_stderr=lambda line: None, output_limit=65536)
    except subprocess.TimeoutExpired as error:
        obs.event('interaction.media_upload.failed', error_code='storage_write_failed', error_phase='storage_write', error_type='TimeoutExpired', reason='wall_clock_limit',
                  byte_limit=byte_limit, budget_seconds=round(remaining, 3), side_effect_state='unknown')
        raise OperationError(Failure('storage_write_failed', '卡片预览保存超时', 'storage_write',
            '原素材未修改，请稍后重试展示；不会重新生成素材', True, 'unknown')) from error
    if result.returncode:
        obs.event('interaction.media_upload.failed', error_code='storage_write_failed', error_phase='storage_write', error_type='UploadChildExit', reason='child_exit',
                  exit_code=result.returncode, byte_limit=byte_limit, side_effect_state='unknown')
        raise OperationError(Failure('storage_write_failed', '卡片预览暂未保存成功', 'storage_write',
            '原素材未修改，请稍后重试展示', True, 'unknown'))
    try:
        response = json.loads(result.stdout)
        if (not isinstance(response, dict) or type(response.get('ok')) is not bool
                or response['ok'] and not isinstance(response.get('ref'), dict)):
            raise ValueError('Invalid child result')
    except (ValueError, TypeError):
        response = {'ok': False, 'error_type': 'InvalidUploadResult'}
    if not response.get('ok'):
        kind = response.get('error_type', '')
        reason = response.get('reason')
        if not isinstance(reason, str):
            reason = 'invalid_child_result'
        obs.event('interaction.media_upload.failed', error_code='storage_write_failed', error_phase='storage_write',
                  boundary=boundary_detail(response.get("boundary")),
                  error_type=kind if isinstance(kind, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', kind) else 'UploadError',
                  reason=reason if reason in {'source_missing', 'preview_size_limit', 'storage_write_failed'} else 'invalid_child_result',
                  byte_limit=byte_limit, actual_bytes=response.get('actual_bytes') if type(response.get('actual_bytes')) is int else None,
                  side_effect_state='unknown')
        message = {'source_missing':'卡片预览所需的素材文件缺失',
                   'preview_size_limit':'卡片预览文件超过大小限制',
                   'invalid_child_result':'卡片预览保存进程未返回有效回执'}.get(reason,'卡片预览暂未保存成功')
        raise OperationError(Failure('storage_write_failed', message, 'storage_write',
            '请先核对原素材和预览保存状态', reason == 'storage_write_failed', 'unknown'))
    return response['ref']


def _object(path, manifest, store, kind, *, deadline, check=None, byte_limit=MAX_PREVIEW_BYTES):
    if not isinstance(path, str) or len(path) > 2048:
        return None
    if path.startswith(WORKSPACE + '/'):
        key = require_file(manifest, path[len(WORKSPACE) + 1:])
        ref = manifest[key]
        local = None
    elif path.startswith(REPOSITORY + '/templates/'):
        key = path[len(REPOSITORY + '/templates/'):]
        local = resolve_material_file(key, view=current())
        if local.stat().st_size > byte_limit:
            raise ValueError('卡片素材过大，请使用预览版本')
    else:
        raise ValueError('卡片素材必须属于当前对话或已绑定的素材版本')
    media_type = mimetypes.guess_type(key)[0]
    if media_type not in {'image': IMAGE_TYPES, 'video': VIDEO_TYPES, 'audio': AUDIO_TYPES}[kind]:
        raise ValueError('卡片媒体类型不匹配')
    if local is not None:
        ref = _put(local, store, deadline=deadline, check=check, byte_limit=byte_limit)
    if ref.get('size', byte_limit + 1) > byte_limit:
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


def freeze(raw, spec, manifest, store, *, check=None, deadline=None):
    """raw comes only from gate-resolve, never from model request fields."""
    deadline = deadline if deadline is not None else monotonic() + value('DSH_TOOL_TIMEOUT_SECONDS')
    result = {}
    modality = spec['media_modality']
    if not isinstance(raw, dict) or len(raw) > 12:
        raise ValueError('素材解析结果无效')
    for option in spec['options']:
        if check: check()
        if monotonic() >= deadline:
            raise TimeoutError('卡片素材准备超过本次处理期限')
        source = raw.get(option['id'])
        if not isinstance(source, dict):
            raise ValueError('卡片素材解析失败')
        if source.get('audio') and (modality != 'image' or not option.get('ref_token', '').startswith('char:')):
            raise ValueError('只有角色图片选项可以附带已绑定干声试听')
        image = _object(source['image'], manifest, store, 'image', deadline=deadline, check=check) if source.get('image') else _official_image(source.get('image_url'))
        video = _object(source['video'], manifest, store, 'video', deadline=deadline, check=check) if modality == 'video' and source.get('video') else None
        audio = None
        if source.get('audio'):
            remaining = MAX_PREVIEW_BYTES - (image or {}).get('object_ref', {}).get('size', 0)
            audio = _object(source['audio'], manifest, store, 'audio', deadline=deadline, check=check, byte_limit=remaining)
        media = [value for value in (image, video, audio) if value]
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
    if check: check()
    if monotonic() >= deadline:
        raise TimeoutError('卡片素材准备超过本次处理期限')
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
