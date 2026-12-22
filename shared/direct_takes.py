"""Project already settled assets into a portable V6 run. No storage, SQL or provider I/O."""
from copy import deepcopy
import re

from . import credit_ledger, db, direct_chain, direct_execution, direct_snapshot, direct_story, generation_scope, run_state
from .business import checked_id
from .errors import OperationError
from .objects import WORKSPACE
from .runtime_config import OPTIONS, value


_UUID = re.compile('[0-9a-f]{32}')
_ARCHIVE = re.compile(r'([A-Za-z0-9][A-Za-z0-9_.-]{0,95})_v([0-9]+)\.(?:jpg|jpeg|png|mp4)(?:/.*)?')
_FORMATS = {'image/jpeg': ('jpg', 18_000_000), 'image/png': ('png', 18_000_000),
            'video/mp4': ('mp4', 50_000_000)}
_CAPACITY = '方案或工作区没有足够的版本归档空间，请减少本批目标或联系管理员核对原件'


def _require(ok, message='生成记录与原方案或交付原件不一致，请核对原任务'):
    if not ok:
        raise ValueError(message)


def asset_id(job_id, target):
    return db.fingerprint(['direct-asset-v1', job_id, target])[:32]


def _asset(row, target, job_id, domain):
    aid = asset_id(job_id, target)
    _require(type(row) is dict and row.get('id') == aid)
    mime = row.get('media_type')
    _require(type(mime) is str and mime in _FORMATS and mime.startswith(domain + '/'))
    ext, maximum = _FORMATS[mime]
    ref = row.get('object_ref')
    _require(row.get('name') == f'{aid}-{target}.{ext}' and type(ref) is dict
             and ref.keys() == {'size', 'sha256'} and type(ref['size']) is int and 0 < ref['size'] <= maximum
             and type(ref['sha256']) is str and re.fullmatch('[a-f0-9]{64}', ref['sha256']))
    return ext, dict(ref)


def _workspace(state, manifest):
    _require(type(state) is dict and type(manifest) is dict and 'generation_auth' not in state
             and 'generation_execution' not in state)
    run = checked_id(state.get('run_id'))
    _require('..' not in run and type(state.get('summary', {})) is dict)
    prefix = f'runs/{run}/generated/'
    _require(len(manifest) <= value('CONVERSATION_WORKSPACE_MAX_FILES'), _CAPACITY)
    _require(not any(p in manifest for p in ('runs', f'runs/{run}', prefix[:-1])))
    floors = state.get('take_version_floors') or {}
    _require(type(floors) is dict)
    floors = dict(floors)
    # Removed shots may still have immutable files in the very same run.
    for name, ref in manifest.items():
        _require(type(name) is str and 0 < len(name) <= 1000 and type(ref) is dict)
        if name.startswith(prefix) and (match := _ARCHIVE.fullmatch(name[len(prefix):])):
            target, number = match.groups()
            _require(len(number) <= 10 and type(floors.get(target, 0)) is int)
            floors[target] = max(int(number), floors.get(target, 0))
    return floors


def _versions(row, floor):
    takes = row.get('takes', [])
    _require(type(takes) is list and len(takes) <= run_state.MAX_MARKERS)
    prior = row.get('take_version_floor', 0)
    _require(all(type(v) is int and 0 <= v < 2**31 for v in (floor, prior)))
    versions, names = set(), set()
    for take in takes:
        _require(type(take) is dict)
        version = take.get('version', 0)
        name = take.get('take_id')
        # V6 also permits an original source without a generated version.
        _require(type(version) is int and 0 <= version < 2**31
                 and (version or take.get('is_original_source') is True or name == 'orig')
                 and version not in versions
                 and (name is None or type(name) is str and name not in names))
        versions.add(version)
        names.add(name)
    return takes, max(floor, prior, max(versions, default=0)) + 1


def _ready(role, row):
    _require(row.get('enabled', True) is True and row.get('status') in ('pending', 'pending_repair')
             and not row.get('active_task_id') and not row.get('active_idempotency_key')
             and (role == 'image' or row.get('shot_state') == 'generate'))


def _record(run, target, version, ext, job_id, model, route, prompt, ref):
    _require(0 < version < 2**31)
    name = f'{target}_v{version}'
    key = f'runs/{run}/generated/{name}.{ext}'
    # The V6 identity is our durable request key, never an upstream task or endpoint.
    return key, dict(take_id=name, version=version, local_path=WORKSPACE + '/' + key, result_url=None,
                     model=model, route_used=route, prompt=prompt, input_history_status='recorded',
                     task_id=direct_execution.request_key(job_id, target), media_job_id=job_id,
                     asset_id=asset_id(job_id, target), **ref)


def _activate(row, role, take):
    _ready(role, row)
    takes = list(row.get('takes', []))
    row['takes'] = takes
    _require(all(t.get('take_id') != take['take_id'] for t in takes))
    takes.append(take)
    for key in ('active_task_id', 'active_task_route', 'active_task_started_at', 'active_task_model',
                'selected_take', 'selected_take_version', 'error', 'needs_regen', 'stale_reason',
                'duration_actual_sec', 'latest_qc_report', 'l0_tech_audit', 'tech_ok', 'tech_warnings',
                'tech_blockers', 'node_id', 'repair_note', 'completed_at', 'started_at'):
        row.pop(key, None)
    fields = dict(status='completed', active_take_index=len(takes)-1, result_url=None,
                  model_used=take['model'], route_used=take['route_used'], task_id=take['task_id'])
    fields['local_path' if role == 'image' else 'generated_local_path'] = take['local_path']
    row.update(fields)
    return fields


def _refresh(state, paths):
    shots = state.get('video_shots', [])
    extra = bindings = 0
    if paths:
        for group in (state.get('design_image_stage', []), shots):
            for row in group:
                for ref in row.get('ref_images') or []:
                    stage = ref.get('stage_ref') if type(ref) is dict else None
                    if type(stage) is str and stage in paths:
                        extra += len(paths[stage]) + 20
                        bindings += 1
                        ref['local_path'] = paths[stage]
                        ref.pop('uploaded_url', None)
    state.setdefault('summary', {})['completed_generate_shots'] = sum(
        row.get('shot_state') == 'generate' and row.get('status') == 'completed' for row in shots)
    return extra, bindings


def _check_limits(state, manifest, count, *, reserve_bytes=0, reserve_markers=0):
    _require(len(manifest) <= value('CONVERSATION_WORKSPACE_MAX_FILES')
             and count + 1 <= value('MEDIA_WORKSPACE_WRITE_LIMIT')
             and len(db.encode(manifest).encode()) <= value('MEDIA_WORKSPACE_MANIFEST_BYTES'), _CAPACITY)
    maximum = value('STORYBOARD_REVISION_STATE_BYTES') if reserve_bytes else run_state.HARD_BYTES
    try:
        run_state.measure(state, maximum - reserve_bytes, marker_limit=run_state.MAX_MARKERS - reserve_markers)
    except OperationError:
        raise ValueError(_CAPACITY) from None


def reserve(state, manifest, targets):
    """Admission only. Simulate the exact expansion, including shared references and review rows."""
    _require(type(targets) in (tuple, list) and 0 < len(targets) <= credit_ledger.MAX_ITEMS
             and all(type(t) is str for t in targets) and len(set(targets)) == len(targets))
    floors = _workspace(state, manifest)
    preview, files = deepcopy(state), dict(manifest)
    index = direct_story._index(preview)
    _require(all(t in index for t in targets) and len({index[t][0] for t in targets}) == 1)
    run = state['run_id']
    paths = {}
    # Budget the new summary and all additions, never count deleted stale
    # fields as free space. Any subset can settle and keep its siblings intact.
    size, markers = 80, 4
    for target in targets:
        role, row = index[target]
        _, version = _versions(row, floors.get(target, 0))
        ext = 'jpg' if role == 'image' else 'mp4'
        ref = dict(sha256='0'*64, size=_FORMATS['image/jpeg' if role == 'image' else 'video/mp4'][1])
        # MediaRoute permits 128 ASCII characters per public identifier.
        key, take = _record(run, target, version, ext, '0'*32, 'x'*128, 'x'*128, direct_story.compiled_prompt(row), ref)
        _require(key not in files)
        files[key] = ref
        fields = _activate(row, role, take)
        if row.get('continue_from_shot'):
            # One receipt of bounded IDs, two digests and a versioned offset.
            size += 1024
            markers += 16
        size += len(db.encode(dict(fields, takes=[take])).encode()) + 2
        markers += len(fields) + len(take) + 4
        if role == 'image':
            paths['design:' + target] = take['local_path']
    extra, bindings = _refresh(preview, paths)
    files[f'runs/{run}/run_state.json'] = dict(sha256='0'*64, size=run_state.HARD_BYTES)
    _check_limits(state, files, len(targets), reserve_bytes=size + extra, reserve_markers=markers + bindings)
    generation_scope.prepare(preview, files)


def _original(job, state, items):
    _require(type(job) is dict and job.get('kind') == 'run_generation'
             and type(job.get('id')) is str and _UUID.fullmatch(job['id'])
             and type(items) is dict and len(items) <= credit_ledger.MAX_ITEMS)
    payload = job.get('payload')
    if type(payload) in (str, bytes):
        _require(len(payload) <= OPTIONS['GENERATION_INPUT_MAX_BYTES'][2])
    args = db.decode(payload)
    _require(type(args) is dict)
    batch, inputs = direct_snapshot._approved(args.get('_direct_snapshot'), args.get('quote_digest'))
    settings = args.get('_generation_settings')
    _require(type(state.get('generation_settings')) is dict)
    _require((job.get('owner_id'), job.get('conversation_id'), job.get('run_id'), job.get('generation_domain'))
             == (batch.owner_id, batch.conversation_id, batch.run_id, batch.domain)
             and args.get('shot_ids') == list(batch.targets) and items.keys() <= set(batch.targets)
             and type(args.get('approval_id')) is str and _UUID.fullmatch(args['approval_id'])
             and args.get('_direct_order') == 'direct.' + args['approval_id']
             and state.get('owner_id') in (None, '', batch.owner_id)
             and state.get('conversation_id') in (None, '', batch.conversation_id)
             and state.get('run_id') == batch.run_id and type(state.get('plan_version')) is int
             and state['plan_version'] == batch.revision and type(settings) is dict
             and settings == state['generation_settings'].get(batch.domain)
             and settings.get('model') == batch.route.model
             and settings.get('provider', batch.route.provider) == batch.route.provider
             and settings.get('selection_revision') == batch.selection_revision)
    return batch, inputs


def apply(state, manifest, root, job, items):
    """Return portable state and manifest. The caller fences scope, settlement and workspace CAS."""
    floors = _workspace(state, manifest)
    batch, inputs = _original(job, state, items)
    updated, files = deepcopy(state), dict(manifest)
    index = direct_story._index(updated, retained=True)
    paths = {}
    added = 0
    for target, (intent, reference) in zip(batch.targets, inputs, strict=True):
        if target not in items:
            continue
        _require(target in index and index[target][0] == batch.domain)
        role, row = index[target]
        ext, ref = _asset(items[target], target, job['id'], role)
        takes, version = _versions(row, floors.get(target, 0))
        request = direct_execution.request_key(job['id'], target)
        matches = [t for t in takes if t.get('media_job_id') == job['id'] or t.get('task_id') == request]
        if matches:
            _require(len(matches) == 1)
            version = matches[0].get('version', 0)
        key, take = _record(batch.run_id, target, version, ext, job['id'], batch.route.model,
                            batch.route.ref.route_id, intent.prompt, ref)
        if matches:
            _require(all(k in matches[0] and type(matches[0][k]) is type(v) and matches[0][k] == v
                         for k, v in take.items()) and files.get(key) == ref
                     and type(files[key].get('size')) is int)
            continue
        if intent.mode == direct_chain.MODE:
            edge = direct_story._batch_image(row, index, batch.targets, batch.route, root)
            _require(edge and edge[1].identity() == reference and ext == 'png'
                     and reference['target'] in items and items[reference['target']]['media_type'] == 'image/jpeg')
            actual, aid = edge[0], None
        elif intent.mode == 'template_to_video':
            _require(len(batch.targets) == 1)
            aid, actual = direct_story.gesture_intent(updated, row, batch.route, root, retained=True)
        elif intent.mode == 'continuation_to_video':
            from . import direct_tail
            source = direct_tail.original(row, index, batch.run_id, files, root)
            _require(len(batch.targets) == 1 and type(reference) is list and len(reference) == 1
                     and direct_tail.validate(reference[0], target) == source)
            aid = (source.asset,)
            actual = direct_story.continuation_intent(updated, row, batch.route, root, source, retained=True)
            row['continuation_binding'] = direct_tail.binding(reference[0], job['id'])
        elif intent.mode == 'design_to_video':
            from .direct_design import original
            design = original(row, index, batch.run_id, files, root)
            _require(len(batch.targets) == 1 and type(reference) is list and len(reference) == 1
                     and reference[0]['sha256'] == design.sha256 and reference[0]['size'] == design.size)
            aid = (design.asset,)
            actual = direct_story.design_intent(updated, row, batch.route, root, design, retained=True)
        else:
            aid = direct_story._inputs(row, role)
            _require(direct_story._prompt(row, aid, root) == intent.prompt)
            actual = (direct_story._image(row, batch.route, intent.prompt, aid) if role == 'image'
                      else direct_story._video(updated, row, intent.prompt, retained=True))
            direct_story._check_routes(row, batch.route, intent)
        if direct_chain.symbolic(reference):
            _require(intent.mode == direct_chain.MODE and aid is None)
        elif type(reference) is list:
            _require(aid == tuple(ref['asset_id'] for ref in reference))
        else:
            _require((not reference or reference.get('source') == 'asset')
                     and aid == (reference['asset_id'] if reference else None))
        _require(actual == intent and key not in files)
        _activate(row, role, take)
        files[key] = ref
        if role == 'image':
            paths['design:' + target] = take['local_path']
        added += 1
    if added:
        _refresh(updated, paths)
    _check_limits(updated, files, added)
    return updated, files
