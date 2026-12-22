"""Restore only explicitly referenced uploads before the local plan compiler."""
import json
from pathlib import Path
import re
import tempfile
from time import monotonic

from shared import db
from shared.runtime_config import value
from shared.storage_budget import require_space
from shared.storyboard_storage import run as transfer
from shared.workspace import workspace_key


# Upload index wire limits also enforced by core.uploads; not a second cache.
INDEX_BYTES = 4 * 1024 * 1024
INDEX_ITEMS = 2048
MAX_REFERENCES = 64
UPLOAD_ID = re.compile(r'upl_[0-9a-f]{8,16}', re.IGNORECASE)


def selected(arguments, root, manifest):
    root = Path(root).resolve()
    ids, paths = set(), set()
    pending = [arguments]
    visited = 0
    while pending:
        visited += 1
        if visited > 10000:
            raise ValueError('上传引用超过结构校验上限')
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(child for key, child in item.items()
                           if key not in {'remove_refs', 'remove_characters'})
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            parts = [part.strip() for part in item.split(',')]
            if parts and all(part.startswith('upload:') or UPLOAD_ID.fullmatch(part) for part in parts):
                for part in parts:
                    token = part.removeprefix('upload:')
                    if not UPLOAD_ID.fullmatch(token):
                        raise ValueError('上传引用格式无效')
                    ids.add(token)
            elif item.startswith(str(root / 'runs/uploads') + '/'):
                paths.add(workspace_key(item[len(str(root)) + 1:]))
        if len(ids) + len(paths) > MAX_REFERENCES:
            raise ValueError('本次上传引用超过 64 个')
    if not ids and not paths:
        return {}
    index = root / 'runs/uploads/index.json'
    if not index.is_file():
        raise ValueError('当前对话缺少原上传索引，请重新选择附件')
    with index.open('rb') as stream:
        raw = stream.read(INDEX_BYTES + 1)
    if len(raw) > INDEX_BYTES:
        raise ValueError('上传索引超过 4 MiB 上限')
    data = json.loads(raw)
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) > INDEX_ITEMS:
        raise ValueError('上传索引结构或数量无效')
    chosen, seen, matched = {}, set(), set()
    for row in rows:
        token = row.get('upload_id') if isinstance(row, dict) else None
        if not isinstance(token, str) or not UPLOAD_ID.fullmatch(token) or token in seen:
            raise ValueError('上传索引身份无效或重复')
        seen.add(token)
        local = row.get('local_path')
        name = local[len(str(root)) + 1:] if isinstance(local, str) and local.startswith(str(root) + '/') else None
        if token not in ids and name not in paths:
            continue
        if not name or not name.startswith('runs/uploads/'):
            raise ValueError('原上传路径不属于当前对话工作区')
        name = workspace_key(name)
        if not (root / name).resolve().is_relative_to(root):
            raise ValueError('原上传路径不能跳出当前对话工作区')
        # The authenticated, fenced SQL workspace is the authority. A permitted
        # conversation copy retains the original index's conversation IDs;
        # those historical fields must not become a second permission system.
        ref = manifest.get(name)
        if (not isinstance(ref, dict) or len(db.encode(ref).encode()) > 16384
                or type(ref.get('size')) is not int or not 0 < ref['size'] <= value('MAX_UPLOAD_BYTES')
                or ref.get('sha256') != row.get('sha256') or ref['size'] != row.get('size_bytes')
                or not isinstance(ref.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', ref['sha256'])):
            raise ValueError('原上传文件缺失或与已保存的准确对象不一致，请重新选择附件')
        chosen[name] = ref
        matched.add(token)
    if ids - matched or paths - chosen.keys():
        raise ValueError('当前对话找不到指定上传素材，请重新选择附件')
    return chosen


def hydrate(arguments, root, manifest, store, *, check, deadline):
    chosen = selected(arguments, root, manifest)
    # Always fetch the exact immutable object. Existence of a local same-name
    # file is not proof of identity, including after a failed previous compiler.
    for name, ref in sorted(chosen.items()):
        if check:
            check()
        if monotonic() >= deadline:
            raise TimeoutError('上传参考恢复已到工具总时限')
        require_space(root, ref['size'])
        target = Path(root) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.plan-upload-', dir=root) as folder:
            stage = Path(folder) / 'media'
            transfer(store, 'get', stage, ref=ref, check=check, deadline=deadline, purpose='plan_upload')
            if check:
                check()
            stage.replace(target)
    return chosen


def assets(cur, cid, ids):
    """The caller holds the fenced conversation. Lock only this bounded selection."""
    from shared.settings import MAX_INPUT_FILES
    from shared.errors import Failure, OperationError
    if (type(ids) is not list or not 1 <= len(ids) <= MAX_INPUT_FILES
            or any(type(aid) is not str or not re.fullmatch('[a-f0-9]{32}',aid) for aid in ids)
            or len(ids) != len(set(ids))):
        raise ValueError(f'请选择当前对话的附件 ID，每次最多 {MAX_INPUT_FILES} 个，不可重复')
    marks = ','.join(['%s'] * len(ids))
    cur.execute(f"""SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                    WHERE conversation_id=%s AND is_deleted=0 AND id IN ({marks})
                    AND JSON_STORAGE_SIZE(object_ref)<=16384 ORDER BY id LIMIT %s FOR SHARE""",
                (cid,*ids,len(ids)))
    rows = {row['id']:row for row in cur.fetchall()}
    if set(rows) != set(ids):
        raise ValueError('当前对话找不到指定附件')
    for asset in rows.values():
        if not asset['media_type'].startswith(('image/', 'video/', 'audio/')):
            raise OperationError(Failure('plan_attachment_type_unsupported', '只有图片、视频和音频能绑定为分镜素材',
                                         'input_validation', '选择同一对话里的媒体附件'))
        ref = db.decode(asset['object_ref'])
        if (type(ref) is not dict or type(ref.get('size')) is not int
                or not 0 < ref['size'] <= value('MAX_UPLOAD_BYTES')
                or not (type(ref.get('sha256')) is str and re.fullmatch('[a-f0-9]{64}',ref['sha256'])
                        or ref.get('storage') == 'bos' and ref.get('object_id') and ref.get('etag'))):
            raise ValueError('附件缺少有效的原件身份或超出大小上限')
    return {aid:rows[aid] for aid in ids}


def register(tools, rows, *, check, deadline):
    """Stage one immutable original at a time. upload-add only builds the local V6 index."""
    selected = {}
    for aid, asset in rows.items():
        check()
        ref = db.decode(asset['object_ref'])
        require_space(tools.root, 2 * ref['size'])
        filename = re.sub(r'^[0-9a-f]{32}-', '', Path(asset['name']).name)
        suffix = Path(filename).suffix[:12]
        with tempfile.TemporaryDirectory(prefix='.plan-input-', dir=tools.root) as folder:
            source = Path(folder) / ('input' + suffix)
            transfer(tools.store, 'get', source, ref=ref, check=check, deadline=deadline, purpose='plan_upload')
            check()
            registered = tools.cli(['upload-add', '--path', str(source), '--filename=' + filename,
                                    '--mime', asset['media_type']], tools.root, check=check)
        digest = registered.get('sha256')
        if (type(digest) is not str or not re.fullmatch('[a-f0-9]{64}',digest)
                or registered.get('size_bytes') != ref['size'] or ref.get('sha256',digest) != digest
                or registered.get('kind') != asset['media_type'].partition('/')[0]
                or registered.get('upload_id') != 'upl_' + digest[:10]
                or registered['upload_id'] in selected.values()):
            raise ValueError('附件内容重复或与登记的原件不一致，请核对附件')
        selected[aid] = registered['upload_id']
    return selected


def check_role(rows, payload):
    sounds = sum(row['media_type'].startswith('audio/') for row in rows.values())
    if payload is None:
        if sounds:
            raise ValueError('请先创建方案，再用 bind_uploads 明确音频用途')
        return
    role = payload.get('audio_role')
    if sounds and role not in ('voice','bgm') or not sounds and 'audio_role' in payload:
        raise ValueError('请仅在绑定音频时明确用途，角色干声用 voice，背景音乐用 bgm')
    if role == 'bgm' and (sounds != 1 or payload.get('shot_ids')):
        raise ValueError('背景音乐用于全片，每次只能绑定一条，请省略镜头列表')


def check_targets(state, shot_ids, role):
    if role == 'bgm' and shot_ids:
        raise ValueError('背景音乐用于全片，请省略镜头列表')
    if role != 'voice':
        return
    targets = set(shot_ids)
    for shot in state.get('video_shots', []):
        if (not targets and shot.get('shot_state') != 'generate') or (targets and shot['shot_id'] not in targets):
            continue
        spec = shot.get('shot_spec') or {}
        if (shot.get('shot_state') != 'generate' or shot.get('dialogue_mode',spec.get('dialogue_mode')) == 'none'
                or not spec.get('audio_enabled',shot.get('enable_audio',state.get('enable_audio')))):
            raise ValueError('角色干声只能绑定到启用声音且允许对白的待拍镜头，请核对所选镜头')


def require_bound(rows, mapping, state, payload):
    """Do not publish a successful bind when the compiler could not attach a requested input."""
    targets = set((payload or {}).get('shot_ids', []))
    shots = [shot for shot in state.get('video_shots', []) if shot.get('shot_state') == 'generate'
             and (not targets or shot['shot_id'] in targets)]
    for aid, asset in rows.items():
        token = mapping[aid]
        kind = asset['media_type'].partition('/')[0]
        if payload is None and kind == 'image':
            candidates = [*shots, *state.get('design_image_stage', [])]
            ok = any(ref.get('upload_id') == token for row in candidates for ref in row.get('ref_images', []))
            ok = ok or any(bc.get('pack_id') == 'user_' + token for bc in state.get('bound_characters', []))
        elif kind == 'audio' and (payload or {}).get('audio_role') == 'bgm':
            track = state.get('post_assembly', {}).get('aligned_audio_track') or {}
            ok = track.get('upload_id') == token
        elif kind == 'video':
            ok = any(shot.get('source_clip_asset_id') == 'upload://' + token for shot in shots)
        else:
            key = 'ref_images' if kind == 'image' else 'ref_audios'
            ok = bool(shots) and all(any(ref.get('upload_id') == token for ref in shot.get(key, [])) for shot in shots)
        if not ok:
            raise ValueError('所选附件未能绑定到目标镜头，请核对镜头状态和原有素材')


def video_assets(cur, cid, owner, payload, ids):
    from shared import direct_clips, direct_video_refs as refs
    from shared.direct_inputs import InputScope
    rows = assets(cur, cid, list(ids))
    expected = [mime for key, mime in ((refs.IMAGE, 'image/png'), (refs.VIDEO, 'video/mp4'),
                                      (refs.AUDIO, 'audio/wav')) if key in payload]
    scope = InputScope.from_parent(dict(id=cid,owner_id=owner),owner_id=owner,conversation_id=cid)
    for index, aid in enumerate(ids):
        row = rows[aid]
        mime = row['media_type']
        if ('audio/wav' if mime == 'audio/x-wav' else mime) != expected[index]:
            raise ValueError('请核对每个附件的用途和格式，图片需为 PNG，原片需为 MP4，独立声音参考需为 WAV')
        kind = mime.partition('/')[0]
        original = scope.asset(dict(row,conversation_id=cid),kind=kind)
        if original.identity()['size'] > direct_clips.LIMITS[kind]:
            raise ValueError('参考素材超过当前路线的大小限制，请换用较小的原件')
    return rows


def preserve_video_refs(state, compiled):
    """Ordinary V6 edits cannot silently add, drop or retarget an explicit selection."""
    from shared import direct_video_refs as refs
    previous = {shot['shot_id']: shot for shot in state.get('video_shots', [])}
    for shot in compiled.get('video_shots', []):
        before = previous.get(shot['shot_id'], {})
        if refs.attachments(before) != refs.attachments(shot) or before.get(refs.FIELD) != shot.get(refs.FIELD):
            raise ValueError('修改会改变直连视频参考，请先对目标镜头明确解绑')


def _bind_video_refs(state, selected, cid, owner, payload, selection):
    from shared import direct_video_refs as refs, generation_scope
    from time import strftime
    generation_scope.require_run_protocol(state)
    targets, ids = selection
    shots = state.get('video_shots')
    if (state.get('run_id') != selected or state.get('conversation_id') not in (None, '', cid)
            or state.get('owner_id') not in (None, '', owner)
            or 'generation_auth' in state or 'generation_execution' in state
            or type(shots) is not list or not 1 <= len(shots) <= value('GENERATION_SCOPE_TARGET_LIMIT')
            or any(type(shot) is not dict or type(shot.get('shot_id')) is not str for shot in shots)):
        raise ValueError('请核对当前会话的 V6 拍摄方案')
    rows = {shot['shot_id']:dict(shot) for shot in shots}
    if len(rows) != len(shots) or not set(targets).issubset(rows):
        raise ValueError('当前方案找不到目标镜头或编号重复')
    for sid in targets:
        row = rows[sid]
        if (row.get('enabled',True) is not True or row.get('shot_state') != 'generate'
                or row.get('active_task_id') or row.get('status') not in ('pending','pending_repair')):
            raise ValueError('请先确认目标镜头处于待拍或待返修状态')
        existing = refs.attachments(row)
        if ids:
            row[refs.FIELD] = {'shot_id':sid, **{k:v for k,v in payload.items() if k in refs.KEYS}}
            if refs.attachments(row) != ids:
                raise ValueError('请核对目标镜头的直连参考')
        elif existing:
            del row[refs.FIELD]
        else:
            raise ValueError('所选镜头尚未绑定直连视频参考')
    compiled = dict(state,video_shots=list(rows.values()), updated_at=strftime('%Y-%m-%dT%H:%M:%S%z'))
    for field in ('plan_version','video_scope_version','billing_scope_version'):
        version = state.get(field,None if field == 'plan_version' else 1)
        if type(version) is not int or not 1 <= version < 2**63 - 1:
            raise ValueError('当前拍摄方案修订号无效')
        compiled[field] = version + 1
    return compiled


def compile_video_refs(tools, selected, payload, selection, owner, manifest, *, check, deadline):
    """Patch a private copy of the exact portable object, leaving the local compiler cache intact."""
    from shared import direct_video_refs as refs, run_state
    key = f'runs/{selected}/run_state.json'
    original = manifest.get(key)
    if (type(original) is not dict or original.get('storage') is not None
            or {'prefix','object_id','etag'}.intersection(original)
            or type(original.get('size')) is not int or not 0 < original['size'] <= run_state.HARD_BYTES
            or type(original.get('sha256')) is not str or not re.fullmatch('[a-f0-9]{64}',original['sha256'])):
        raise ValueError('找不到当前作品的准确方案，请重新读取')
    check()
    require_space(tools.root, original['size'] + value('STORYBOARD_REVISION_STATE_BYTES'))
    with tempfile.TemporaryDirectory(prefix='.plan-video-', dir=tools.root) as folder:
        path = Path(folder) / 'run_state.json'
        transfer(tools.store,'get',path,ref={k:original[k] for k in ('size','sha256')},
                 check=check,deadline=deadline,purpose='plan_upload')
        check()
        state = run_state.read(path)
        compiled = _bind_video_refs(state,selected,tools.cid,owner,payload,selection)
        run_state.write(path,compiled)
        check()
        updated = transfer(tools.store,'put',path,check=check,deadline=deadline,purpose='plan_upload')
    targets, ids = selection
    visual = 'image' if refs.IMAGE in payload else 'video'
    if refs.IMAGE in payload and refs.VIDEO in payload:
        visual = 'image_and_video'
    result = dict(run_id=selected,plan_version=compiled['plan_version'],catalog_adoptions=[],
                  shot_ids=list(targets),reference_visual=visual if ids else None,
                  reference_audio=refs.AUDIO in payload,cleared=not ids)
    return state, compiled, manifest | {key:updated}, result
