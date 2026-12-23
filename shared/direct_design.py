"""Typed design attachments. A plan selector alone never grants access to bytes."""
from dataclasses import dataclass
import re


def attachment(specs):
    """Return the exact single platform ID, or None for another reference protocol."""
    from .research_selection import MAX_PLAN_TOKENS
    if specs is None:
        return None
    if type(specs) is not list or len(specs) > MAX_PLAN_TOKENS:
        raise ValueError('设计图来源必须为有界引用列表')
    if not any(isinstance(ref, dict) and 'asset_id' in ref for ref in specs):
        return None
    if (len(specs) != 1 or type(specs[0]) is not dict or set(specs[0]) != {'asset_id'} or type(specs[0]['asset_id']) is not str
            or not re.fullmatch('[a-f0-9]{32}', specs[0]['asset_id'])):
        raise ValueError('平台参考图只接受一张当前对话的静态图片附件，请勿混用其他来源')
    return specs[0]['asset_id']


def declared(args):
    """Validate the typed protocol before allowing the local compiler to resolve any references."""
    from .research_selection import _design_operations
    selected = set()
    for operation in _design_operations(args):
        payload = operation.get('payload', {})
        source = attachment(payload.get('source_refs', []))
        alias = attachment(payload.get('ref_images', []))
        if not source and not alias:
            continue
        if (operation.get('stage') not in ('add_design_image','add_ref_image','update_design_image',
                                       'update_ref_image','qc_repair')
                or not source or 'ref_images' in payload or payload.get('require_source_refs', True) is not True):
            raise ValueError('请在设计图的 source_refs 中明确选择单张静态图片附件')
        selected.add(source)
    return sorted(selected)


def _require(ok):
    if not ok:
        raise ValueError('请核对当前镜头唯一绑定的定妆原图和已确认版本，不允许替换或跳过')


def _id(key):
    return type(key) is str and bool(re.fullmatch('[a-f0-9]{32}', key))


@dataclass(frozen=True, slots=True, repr=False)
class Original:
    shot: str
    target: str
    job: str
    asset: str
    sha256: str
    size: int
    base_hash: str

    def verify(self, cur, owner, cid, run, identity):
        """The conversation lock fences the published projection and authenticated decisions."""
        from . import db
        obj = {'sha256': self.sha256, 'size': self.size}
        _require(identity.get('owner_id') == owner and identity.get('version') == identity.get('ref_digest')
                 and identity.get('source') == 'asset' and identity.get('asset_id') == self.asset
                 and identity.get('conversation_id') == cid and identity.get('media_type') == 'image/jpeg'
                 and identity.get('kind') == 'image' and identity.get('sha256') == self.sha256
                 and identity.get('size') == self.size
                 and identity.get('ref_digest') == db.fingerprint({'object': obj, 'key': None}))
        cur.execute("""SELECT state,base_hash,content_hash,source_job_id,media_type,object_ref,
                              confirmation_gate_id,confirmation_revision,confirmation_turn_id
                       FROM design_review_states FORCE INDEX(uk_design_review)
                       WHERE conversation_id=%s AND run_id=%s AND target_id=%s AND is_deleted=0
                         AND JSON_STORAGE_SIZE(object_ref)<=16384 LIMIT 1""", (cid, run, self.target))
        row = cur.fetchone()
        _require(row and row['state'] == 'confirmed' and row['source_job_id'] == self.job
                 and row['base_hash'] == self.base_hash and row['media_type'] == 'image/jpeg'
                 and row['content_hash'] == db.fingerprint([self.base_hash, self.job])
                 and db.decode(row['object_ref']) == obj)
        gate, revision, turn = row['confirmation_gate_id'], row['confirmation_revision'], row['confirmation_turn_id']
        _require((_id(gate) and type(revision) is int and revision > 0 and turn is None)
                 or (_id(turn) and gate is None and revision is None))


class ReferenceCombinationError(ValueError):
    pass


def reference_notice(row):
    # Explain only existing structural failures. Never change the shot or choose a substitute.
    refs = row.get('ref_images')
    if row.get('continue_from_shot'):
        return ''
    from .direct_gesture import TRANSFER
    if TRANSFER in row:
        return ''
    if (row.get('source_clip_local') and row.get('generation_mode') == '原片视觉换角'
            and str(row.get('source_clip_asset_id', '')).startswith('local_asset://bp_')):
        return ('方案已引用模板原片。当前平台未接入这组换角和原片处理参数，'
                '请保留原角色与音轨要求，无需上传视频或重复授权。')
    if type(refs) is not list or not refs:
        return ''
    if len(refs) > 1:
        return ('方案保留多张参考图记录，当前平台的单图试拍无法解析这组绑定。'
                '保留原方案，重复确认或重新上传无法解决。')
    if (type(refs[0]) is dict and not refs[0].get('stage_ref')
            and not row.get('depends_on_design_id')):
        return ('该镜头使用角色或模板原图，当前平台无法按单张定妆图路线试拍。'
                '请核对镜头的参考组合与可用路线，保留原角色和分镜。')
    return ''


def plan_notice(state, designs=None):
    from .runtime_config import value
    rows = state.get('video_shots')
    if type(rows) is not list or len(rows) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        return ''
    for row in rows:
        if (type(row) is not dict or row.get('enabled', True) is not True
                or row.get('shot_state', 'generate') != 'generate' or row.get('status') == 'completed'):
            continue
        if designs is not None and row.get('depends_on_design_id') not in designs:
            continue
        if notice := reference_notice(row):
            return notice
    return ''


def linked(row, index):
    """Resolve only the compiler's one-to-one design edge, never a user path or asset selector."""
    from . import generation_scope
    refs = row.get('ref_images')
    if notice := reference_notice(row):
        raise ReferenceCombinationError(notice)
    _require(type(refs) is list and len(refs) == 1 and type(refs[0]) is dict)
    ref = refs[0]
    target = row.get('depends_on_design_id')
    _require(type(target) is str and target in index and index[target][0] == 'image'
             and row.get('depends_on_design_ids') == [target]
             and generation_scope.dependencies(row) == [target] and ref.get('stage_ref') == 'design:' + target
             and ref.keys() <= {'stage_ref','local_path','owner_name','desc','role_tag','layer_role','replaces_pack_id'})
    design = index[target][1]
    _require(design.get('enabled') is True and design.get('bind_to_shots') == [row['shot_id']]
             and design.get('aspect_ratio') == '1:1' and design.get('image_resolution') in ('2K', '2048x2048')
             and ref.get('owner_name') == ref.get('desc') == (design.get('title') or target)
             and ref.get('role_tag') == (design.get('role_tag') or '参考图')
             and ref.get('layer_role') == design.get('layer_role')
             and not design.get('replaces_pack_ids')
             and ref.get('replaces_pack_id') == design.get('replaces_pack_id'))
    return design


def check_cast(state, row):
    """Verify the compiler's text-only cast. A slot cannot supply media."""
    spec = row.get('shot_spec')
    _require(type(spec) is dict)
    slots = spec.get('slot_bindings')
    ref = row['ref_images'][0]
    pack = ref.get('replaces_pack_id')
    if pack is None and not slots:
        return
    people = state.get('bound_characters')
    _require(type(pack) is str and re.fullmatch('adhoc_[a-f0-9]{8}', pack)
             and row.get('present_pack_ids') == [pack]
             and type(people) is list and len(people) == 1 and type(people[0]) is dict
             and type(slots) is dict and len(slots) == 1)
    person = people[0]
    slot, entries = next(iter(slots.items()))
    _require(type(slot) is str and slot.strip() and person.get('slot_ids') == [slot]
             and spec.get('present_slots') == [slot] and person.get('pack_id') == pack
             and type(person.get('canonical_name')) is str and person['canonical_name'].strip()
             and not any(person.get(key) for key in (
                 'catalog_ref_token', 'has_local_media', 'has_cloud_media', 'has_ready_media',
                 'selected_view_id', 'selected_view_path', 'selected_view_local', 'selected_view_url',
                 'available_views', 'preloaded_audio_count', 'source_kind', 'direct_use_verified')))
    expected = dict(pack_id=pack, name=person['canonical_name'], anchor='',
                    features=person.get('appearance_features'), proportions=person.get('absolute_proportions'))
    _require(all(type(value) is str for value in expected.values()) and entries == [expected])


def check_header(row, prompt):
    """Match the exact plain design label emitted by the V6 shot compiler."""
    ref = row['ref_images'][0]
    title, role = ref.get('owner_name'), ref.get('role_tag')
    _require(all(type(s) is str and s.strip() and '\n' not in s and '\r' not in s for s in (title, role)))
    label = title.strip()
    if role.strip() not in label:
        label += '·' + role.strip()
    prefix = '【当前实绑参考索引】\n- 参考图（按提交顺序严格对应）：[参考图1]（' + label + '）\n'
    _require(prompt.startswith(prefix) and prompt[len(prefix):].strip() and prompt.count('【当前实绑参考索引】') == 1)


def original(row, index, run, manifest, root, reviews=None):
    from . import direct_execution, direct_takes
    from .objects import WORKSPACE
    design = linked(row, index)
    target = design['design_id']
    takes, _ = direct_takes._versions(design, 0)
    position = design.get('active_take_index')
    _require(type(position) is int and 0 <= position < len(takes) and design.get('status') == 'completed'
             and not any(design.get(k) for k in ('active_task_id','needs_regen','result_url','stale_reason')))
    take = takes[position]
    job, version = take.get('media_job_id'), take.get('version')
    _require(_id(job) and version > 0 and take.get('take_id') == f'{target}_v{version}'
             and take.get('task_id') == design.get('task_id') == direct_execution.request_key(job, target)
             and take.get('model') == design.get('model_used') == 'seedream-5.0-pro'
             and take.get('route_used') == design.get('route_used') == 'ark-image'
             and design.get('selected_take') in (None, take['take_id'])
             and design.get('selected_take_version') in (None, version)
             and take.get('input_history_status') == 'recorded' and not take.get('result_url'))
    key = f'runs/{run}/generated/{target}_v{version}.jpg'
    local = take.get('local_path')
    _require(local in (WORKSPACE + '/' + key, str(root) + '/' + key)
             and local == design.get('local_path') == row['ref_images'][0].get('local_path'))
    asset = direct_takes.asset_id(job, target)
    sha, size = take.get('sha256'), take.get('size')
    obj = {'sha256': sha, 'size': size}
    _require(take.get('asset_id') == asset and type(size) is int and 32 < size <= 8 * 1024 * 1024
             and type(sha) is str and re.fullmatch('[0-9a-f]{64}', sha) and manifest.get(key) == obj)
    base = ''
    if reviews is not None:
        review = reviews.get(target)
        _require(review and review['object_ref'] == obj and review['media_type'] == 'image/jpeg')
        base = review['content_hash']
    return Original(row['shot_id'], target, job, asset, sha, size, base)
