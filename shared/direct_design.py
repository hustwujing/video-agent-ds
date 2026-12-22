"""Typed design attachments. A plan selector alone never grants access to bytes."""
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
        raise ValueError('平台参考图只接受一张当前对话的 PNG 附件，请勿混用其他来源')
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
            raise ValueError('请在设计图的 source_refs 中明确选择单张 PNG 附件')
        selected.add(source)
    return sorted(selected)


def reject_legacy(state, args):
    """A disabled catalog cannot turn a bound original into an upload or an unreferenced image."""
    from .runtime_config import value
    if args.get('phase') not in ('design', 'repair'):
        return
    rows = state.get('design_image_stage', [])
    requested = args.get('shot_ids') or []
    limit = value('GENERATION_SCOPE_TARGET_LIMIT')
    if (type(rows) is not list or len(rows) > limit or type(requested) is not list or len(requested) > limit
            or any(type(i) is not str for i in requested)):
        raise ValueError('请核对设计图范围')
    targets = set(requested)
    for row in rows:
        if type(row) is not dict or type(row.get('design_id')) is not str:
            raise ValueError('请核对设计图编号')
        if targets and row.get('design_id') not in targets:
            continue
        if attachment(row.get('ref_images') or []) or attachment(row.get('source_ref_specs') or []):
            raise ValueError('该设计图需要可用的直连路线，请保留原件并重新核对生成设置')
