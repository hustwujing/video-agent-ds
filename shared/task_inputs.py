"""Resolve scoped task references to frozen bytes, not guessed execution paths."""
import mimetypes
from pathlib import Path

from . import db
from .errors import Failure, OperationError
from .library_paths import current,resolve_material_file
from .objects import WORKSPACE, REPOSITORY
from .runtime_config import value
from .task_contract import input_refs, split_ref, VERSION
from .workspace import require_file


class InputMissing(OperationError):
    def __init__(self, refs):
        self.missing_inputs = refs
        super().__init__(Failure('sandbox_input_missing', '任务受阻：所选素材不可用',
                                 'input_validation', '请重新选择素材引用：' + '、'.join(refs)))


def missing(ref):
    raise InputMissing([ref])


def material_file(path):
    try:return resolve_material_file(path,view=current())
    except (OSError,ValueError):missing('material:' + path)


def resolve(spec, cid, manifest, store=None):
    refs = input_refs(spec)
    unique = {}
    for entry in refs:
        unique.setdefault(entry['ref'], []).append(entry['role'])
    if len(unique) > value('SANDBOX_MAX_INPUT_FILES'):
        raise ValueError('沙箱选用的素材文件数量超过配置上限')
    assets = [split_ref(ref)[1] for ref in unique if ref.startswith('asset:')]
    rows = {}
    if assets:
        from .media import inputs
        try:
            rows = {r['id']: r for r in inputs(cid, assets)}
        except ValueError:
            raise InputMissing(['asset:' + aid for aid in assets]) from None
    resolved = []
    for ref, roles in unique.items():
        source, path = split_ref(ref)
        if source == 'workspace':
            try:
                object_ref = manifest[require_file(manifest, path)]
            except (KeyError, ValueError):
                missing(ref)
            name = Path(path).name
        elif source == 'asset':
            row = rows.get(path)
            if not row:
                missing(ref)
            object_ref, name = db.decode(row['object_ref']), row['name']
        else:
            local = material_file(path)
            object_ref = store.put(local) if store else {'size': local.stat().st_size}
            name = local.name
        resolved.append({'ref': ref, 'roles': sorted(set(filter(None, roles))), 'name': name,
                         'size': object_ref['size'], 'object_ref': object_ref,
                         'media_type': mimetypes.guess_type(name)[0] or 'application/octet-stream'})
    if sum(item['size'] for item in resolved) > value('SANDBOX_MAX_INPUT_BYTES'):
        raise ValueError('任务选用的素材总大小超过配置上限')
    return resolved


def describe(context, manifest):
    """Replace host path fields with transfer references and remove legacy tips."""
    fields = {'bgm_path', 'preferred_video', 'generated_video', 'source_video',
              'local_path', 'selected_view_local', 'output_video'}
    entries = []
    seen = set()

    def convert(item, location=''):
        if isinstance(item, list):
            return [convert(v, location + '.' + str(i)) for i, v in enumerate(item)]
        if not isinstance(item, dict):
            return item
        result = {}
        for key, val in item.items():
            if key in {'tips', 'capabilities', 'run_dir'}:
                continue
            label = (location + '.' + key).lstrip('.')
            if key in fields and isinstance(val, str):
                ref = None
                if val.startswith(WORKSPACE + '/'):
                    path = val[len(WORKSPACE) + 1:]
                    if path in manifest:
                        ref = 'workspace:' + path
                elif val.startswith(REPOSITORY + '/templates/'):
                    path = val[len(REPOSITORY + '/templates/'):]
                    try:
                        split_ref('material:' + path)
                        material_file(path)
                        ref = 'material:' + path
                    except (ValueError, OperationError):
                        pass
                result[key] = {'ref': ref} if ref else None
                if ref and (ref, label) not in seen:
                    entries.append({'ref': ref, 'role': label})
                    seen.add((ref, label))
            else:
                result[key] = convert(val, label)
        return result

    metadata = convert(context)
    return {'protocol_version': VERSION, 'run_id': context.get('run_id'), 'metadata': metadata,
            'inputs': entries, 'capabilities': context.get('capabilities', {}),
            'edit_script_contract': 'run_edit_script 使用 input_mode=selected，并把所选 workspace:<路径> 的路径部分传 workspace_paths，'
                                    '把附件 ID 传 upload_ids。只有明确不需要任何输入文件时才选 none。'
                                    '读取本上下文不等于传输文件；执行时用 edit_kit.require_input(ref="workspace:<所选路径>" 或 "asset:<附件ID>")。这些字段不绑定 role，inputs 中的 role 仅供通用沙箱 input_refs 显式绑定；不得在自定义剪辑中照搬。',
            'contract': '仅为可选素材元数据。将所选 inputs 条目原样传入 run_sandbox_task.input_refs，'
                        '并声明 input_mode=selected。沙箱 load_context() 只提供 inputs（含 roles/local_path）和 capabilities；'
                        '不自动注入 metadata 中的业务字段。文件任务声明 result_mode=files 和 expected_artifacts，'
                        '正文任务声明 result_mode=text。交付用 artifact_path；没有隐含 OUTPUT_PATH。'}
