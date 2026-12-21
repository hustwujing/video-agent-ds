"""Direct, byte-preserving delivery from this input's pinned blueprint only."""
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from time import monotonic

from shared import db, interaction_media, library_paths, process, telemetry as obs, turns
from shared.errors import Failure, OperationError
from shared.runtime_config import value


def enabled():
    return bool(value('TEMPLATE_ORIGINAL_ENABLED') and value('LIBRARY_SYNC_ENABLED'))


def policy():
    common = ('模板示范视频是整份参考文件，可能与剪辑版时长或平台母版不同。'
              '保留动作、局部角色或声音的改编与整片原样交付要分清。'
              '选择卡禁止自拟原样交付选项，不得用沙箱、重拍、合片绕过开关。')
    if not enabled():
        return common + ('当前关闭原片直发。从首次推荐、角色选择到交付均不得提供整片照搬、'
                         '全员不换或原样下载的选项。用户主动询问时说明未开启，可改编或上传视频。')
    return common + ('本轮先 catalog_get 读蓝图。仅 original_delivery.available=true 时可提供原片。'
                     '需要选择时用 ask_user 的 original_blueprint_id 添加标准选项，其他选项只列改编方向。'
                     '只保留角色未必要求原样，意图不明先澄清。用户明确索取原片或选中 original: 选项后，'
                     '本轮重新 catalog_get 对应蓝图，调用 deliver_original 后停止。无需上传、换角、立项、审批或生成。'
                     '对话附件为空不能据此判断原片不可用。不可用时说明原因，不提供原样或全部保留的选项。')


@dataclass(frozen=True)
class Demo:
    item: int
    version: int
    path: Path
    media_type: str
    duration: float
    size: int


def inspect_demo(item, blueprint, check):
    if (not enabled() or not item or item['kind'] != 'blueprint'
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', item['slug'])):
        return None
    root = library_paths.current() / 'blueprints' / item['slug']
    try:
        marker = root / '.package.json'
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 4096:
            return None
        pinned = json.loads(marker.read_bytes())
        if (not isinstance(pinned, dict) or pinned.get('item_id') != item['id']
                or pinned.get('item_version') != item['bound_version']):
            return None
        manifest = root / 'manifest.json'
        if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > value('LIBRARY_METADATA_BYTES'):
            return None
        data = json.loads(manifest.read_bytes())
        if (not isinstance(data, dict) or data.get('schema_version') != 'template.blueprint/v3'
                or data.get('blueprint_id') != blueprint):
            return None
        refs = data.get('reference_assets')
        demo = refs.get('preview_demo') if isinstance(refs, dict) else None
        key = demo.get('demo_video_path') if isinstance(demo, dict) else None
        if not isinstance(key, str) or not 1 <= len(key) <= 2048:
            return None
        relative = PurePosixPath(key)
        if (relative.is_absolute() or relative.as_posix() != key or '\\' in key
                or any(part.startswith('.') for part in relative.parts)):
            return None
        mime = {'.mp4':'video/mp4', '.mov':'video/quicktime', '.webm':'video/webm'}.get(relative.suffix.lower())
        path = root.resolve(strict=True) / relative
        if not mime or path.resolve(strict=True) != path or not path.is_file():
            return None
        size = path.stat().st_size
        if not 0 < size <= interaction_media.MAX_PREVIEW_BYTES:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    if check:
        check()
    try:
        probe = process.run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file',
            '-format_whitelist', 'mov,matroska', '-max_alloc', '16777216', '-select_streams', 'V:0',
            '-show_entries', 'stream=width,height:format=duration', '-of', 'json', str(path)],
            timeout=5, check=check, on_stderr=lambda line: None, output_limit=4096)
        if probe.returncode:
            return None
        doc = json.loads(probe.stdout)
        stream = doc['streams'][0]
        duration = float(doc['format']['duration'])
        if not (stream['width'] > 0 and stream['height'] > 0 and 0 < duration < float('inf')):
            return None
    except (OSError, subprocess.TimeoutExpired, KeyError, IndexError, TypeError, ValueError):
        return None
    return Demo(item['id'], item['bound_version'], path, mime, duration, size)


# Untyped text has no authority. Reject promises of unchanged delivery even on
# legacy cards. Words about retaining movement or voices alone are valid edits.
_OFFER = re.compile(r'(?:原片|原版|原视频|原文件|原素材).{0,12}(?:原样|直发|直出|下载|直接交付|不做修改)'
                    r'|(?:下载|直发|直接发|直接给|交付|拿到|原样).{0,8}(?:原片|原版|原视频|原文件)'
                    r'|(?:全部|完全|整片|原封不动).{0,6}(?:保留原片|不改|照搬|原样)'
                    r'|(?:原样|不改动|照原版|原封不动).{0,4}(?:出片|交付|发送)|不(?:换|改)(?:任何|全部)(?:元素|内容)'
                    r'|(?:原片|原版|原视频)(?:全部|完全|保持)?(?:不变|照用|不动|不改)|原样保留(?:原片|原版|原视频)')
_KEEP_CAST = re.compile(r'(?:保留|沿用|使用|照用)(?:全部|所有)?(?:原片|原版|原来|原视频|原作)(?:中|里)?(?:的)?.{0,12}(?:人物|角色|主角|演员|舞者|阵容)|(?:不换人|不换角|全员保留)')
_EDIT = re.compile(r'(?:替换|更换|换成|换掉|改成|改为|改编|重绘|重拍|重做|修改|换|改)(?:掉|变)?(?:其他|另一|新的|新|背景|场景|画风|风格|服装|配音|音乐|动作|角色|人物|造型|台词|字幕|环境|道具)')


def prepare_card(spec, demos):
    if spec.get('gate_type') == 'clarify_choice':
        for option in spec.get('options', []):
            if not isinstance(option, dict):
                continue
            text = ''.join(str(option.get(k, '')) for k in ('label','subtitle','badge'))
            text = ''.join(text.split())
            if (str(option.get('ref_token', '')).strip().startswith('original:') or _OFFER.search(text)
                    or (_KEEP_CAST.search(text) and not _EDIT.search(text) and (not enabled() or not demos))):
                raise ValueError('请仅列实际改编选项。原样交付仅可用本轮可用的标准原片选项，不能手写')
    if 'original_blueprint_id' not in spec:
        return spec
    spec = dict(spec)
    key = spec.pop('original_blueprint_id')
    if not enabled() or key not in demos:
        raise ValueError('当前方案未开放原片直发，请只列可行的改编选项')
    if (spec.get('gate_type') != 'clarify_choice' or spec.get('media_modality', 'text') != 'text'
            or spec.get('selection_mode', 'single') != 'single' or spec.get('allow_refresh')
            or spec.get('refresh_of') or not spec.get('options')):
        raise ValueError('原片选项需要不可刷新的单选文字澄清卡，另列 1–11 个改编选项')
    spec['options'] = [*spec['options'], dict(id='original:'+key, ref_token='original:'+key,
        label='直接获取参考视频原文件', subtitle='完整示范视频，可能与剪辑版时长不同。无需生成。')]
    return spec


def selected_original(request):
    selected = request.get('selected')
    if (request.get('action') == 'select' and request.get('gate_type') == 'clarify_choice'
            and isinstance(selected, list) and len(selected) == 1):
        token = selected[0].get('ref_token', '')
        if (isinstance(token, str) and selected[0].get('id') == token
                and re.fullmatch(r'original:[A-Za-z0-9_-]{1,100}', token)):
            return token.split(':', 1)[1]
    return None


def fulfill_selection(tools, key):
    """Honor the committed choice directly, without a second model decision."""
    if not enabled():
        raise disabled_error()
    obs.event('assistant.original.selected', operation='catalog_get')
    try:
        detail = tools.call('catalog_get', {'type':'blueprint', 'id':key})
    except KeyError:
        detail = {}
    if not detail.get('original_delivery', {}).get('available'):
        raise OperationError(Failure('original_unavailable', '当前方案已无可直发的参考视频',
                                     'material_access', '请选择其他方案或上传已有视频'))
    obs.event('assistant.original.dispatch', operation='deliver_original')
    return tools.call('deliver_original', {'blueprint_id':key})


def disabled_error():
    return OperationError(Failure('original_delivery_disabled', '当前未开启原片直发',
        'material_access', '可以改编或上传已有视频，不要重拍或改用沙箱'))


def deliver(tools, blueprint):
    if not enabled():
        raise disabled_error()
    demo = tools.originals.get(blueprint)
    if not demo or tools.source not in {'user','interaction'}:
        raise ValueError('仅在用户明确索取后，用本轮 catalog_get 已确认可直发的蓝图编号')
    if tools.source == 'interaction' and selected_original(tools.request) != blueprint:
        raise ValueError('请按用户实际选择继续，未选择这份原片')
    aid = db.fingerprint(['original', tools.cid, tools.turn, demo.item, demo.version])[:32]
    receipt = {'delivered':True, 'asset_id':aid, 'message':'参考视频原文件已作为附件发送，请停止，无需再发链接'}
    with db.tx() as cur:
        turns.assert_running(cur, tools.cid, tools.turn, tools.lease)
        if _exists(cur, tools.cid, aid):
            return receipt
    try:
        ref = interaction_media._put(demo.path, tools.store, check=tools.check,
            deadline=monotonic()+value('DSH_TOOL_TIMEOUT_SECONDS')-15, byte_limit=interaction_media.MAX_PREVIEW_BYTES)
    except OperationError as error:
        failure = error.failure
        raise OperationError(Failure(failure.code, '参考视频原文件暂未保存为附件；' + failure.message, failure.phase,
            '原文件仍在，请稍后核对附件，不需要生成', False, failure.side_effect_state)) from error
    if ref['size'] != demo.size:
        raise OperationError(Failure('original_size_changed','参考视频大小已变化，未发送附件',
                                     'material_access','重新检查当前方案文件'))
    with db.tx() as cur:
        turn = turns.assert_running(cur, tools.cid, tools.turn, tools.lease, with_source=True)
        if _exists(cur, tools.cid, aid):
            return receipt
        cur.execute('SELECT id FROM material_items WHERE id=%s AND is_deleted=0 FOR SHARE', (demo.item,))
        active = cur.fetchone()
        cur.execute('SELECT 1 FROM material_revocations FORCE INDEX(idx_material_revoked_item) WHERE item_id=%s AND (item_version IS NULL OR item_version=%s) '
                    'AND is_deleted=0 LIMIT 1', (demo.item, demo.version))
        if cur.fetchone() or not active or not enabled():
            raise OperationError(Failure('original_unavailable','当前版本已不可直发','material_access','请选择其他方案'))
        name = aid + '-参考视频原文件' + demo.path.suffix.lower()
        url = f'./api/conversations/{tools.cid}/assets/{aid}'
        cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,%s,%s)',
                    (aid, tools.cid, name, demo.media_type, db.encode(ref)))
        db.event(cur, tools.cid, 'assistant.message', {
            'text': f'这是方案中的参考视频原文件（{demo.duration:.2f} 秒），没有重新生成或转码。\n\n[下载原片]({url}?download=true)',
            'assets':[dict(id=aid, name=name, media_type=demo.media_type, url=url)],
            'root_turn_id':tools.root_turn_id, 'root_queued_at':tools.root_queued_at,
        }, tools.turn, turn_source=turn['source'])
    obs.event('assistant.original.delivered', asset_id=aid, bytes=demo.size)
    return receipt


def _exists(cur, cid, aid):
    cur.execute('SELECT id FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0 LIMIT 1', (aid, cid))
    return bool(cur.fetchone())
