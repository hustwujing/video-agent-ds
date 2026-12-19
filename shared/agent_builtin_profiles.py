"""Four immutable release assets, loaded before settings SQL transactions."""
import hashlib
import json
from pathlib import Path
from types import MappingProxyType


NAMES = ('default', 'anime_comedy', 'suspense_short_drama', 'narrative_explainer')
ROOT = Path(__file__).resolve().parents[1] / 'experiments/video-agent/prompts/script_writer'
MAX_BYTES = 262144


def _text(path, maximum):
    with path.open('rb') as source:
        body = source.read(maximum + 1)
    if not body or len(body) > maximum:
        raise ValueError('内置创作偏好文件为空或超过发布边界')
    return body.decode('utf-8')


def _load():
    registry = json.loads(_text(ROOT / 'registry.json', 16384))
    profiles = registry['profiles']
    if (registry['schema_version'] != 'updream.prompt_registry/v1'
            or registry['agent'] != 'script_writer' or set(profiles) != set(NAMES)):
        raise ValueError('内置编剧创作偏好清单与发布协议不符')
    result = {}
    for name in NAMES:
        item = profiles[name]
        if item['path'] != f'profiles/{name}.md' or not 1 <= len(item['label']) <= 80:
            raise ValueError('内置编剧创作偏好路径或名称无效')
        path = (ROOT / item['path']).resolve(strict=True)
        if not path.is_relative_to(ROOT.resolve()):
            raise ValueError('内置编剧创作偏好超出发布目录')
        text = _text(path, MAX_BYTES)
        body = text.encode('utf-8')
        result[name] = MappingProxyType({'name': name, 'label': item['label'], 'text': text,
            'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()})
    return MappingProxyType(result)


_PROFILES = _load()


def entries(role):
    if role != 'script_writer':
        return []
    return [{'name': name, 'label': item['label'], 'size': item['size'],
             'reference': {'builtin': name, 'sha256': item['sha256']}}
            for name, item in _PROFILES.items()]


def read(role, reference):
    if (role != 'script_writer' or not isinstance(reference, dict)
            or set(reference) != {'builtin', 'sha256'}
            or not isinstance(reference['builtin'], str)):
        raise ValueError('请选择当前角色的准确内置创作偏好')
    item = _PROFILES.get(reference['builtin'])
    if not item or item['sha256'] != reference['sha256']:
        raise ValueError('内置创作偏好版本已变化，请重新预览并选择；原任务继续保留原版本')
    return dict(item)
