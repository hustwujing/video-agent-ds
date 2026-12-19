"""Resolve this patch's catalog adoptions; only the SQL host grants consent.

The fixed source phase guard inspects supplied binding inputs, not every actor
already present in a plan. Reuse the actual compiler's resolver and pinned
material view; never create a second library index or infer old provenance.
"""
import re
from contextvars import ContextVar

from shared.catalog_selection import binding_inputs, NON_BINDING_STAGES, MAX_PACKS


SKIP_KEYS = frozenset({'remove_refs','remove_characters','replaces_pack_id','replaces_pack_ids'})
_active = ContextVar('catalog_patch_adoptions', default=None)


def record(character, view=None):
    """Observe normalized compiler choices, never authorize or retain pack bodies."""
    active = _active.get()
    if active is None or character.get('schema_version') != 'template.character/v2':
        return
    requested, selected = active
    pack = character['pack_id']
    if pack not in requested:
        return
    locked = view or character.get('_locked_view') or {}
    variant = locked.get('variant_id') or character.get('active_variant_id') or 'default'
    selected.add('char:' + pack + '#' + str(variant))
    if len(selected) > MAX_PACKS:
        raise ValueError('本次采用的角色及造型超过 64 个')


def compile_patch(run_id, stage, payload):
    """Keep source input scope, but check the actual contextual variant choices.

    A bare pack can reuse a run-locked costume or select a style automatically.
    The compiler emits observations while choosing refs; this bounded local
    receipt leaves SQL consent and the publication fence entirely with the host.
    """
    from .orchestrator import patch_run_stage
    requested = resolve(stage, payload)
    packs = {token.split('#', 1)[0][5:] for token in requested}
    selected = set()
    handle = _active.set((packs, selected))
    try:
        state = patch_run_stage(run_id, stage, payload)
    finally:
        _active.reset(handle)
    observed = {token.split('#', 1)[0][5:] for token in selected}
    # Explicit references in other supplied fields retain the source guard even
    # if the compiler did not consume them as image/character inputs.
    selected.update(token for token in requested if token.split('#', 1)[0][5:] not in observed)
    if len(selected) > MAX_PACKS:
        raise ValueError('本次采用的角色及造型超过 64 个')
    return state, sorted(selected)


def resolve(stage, payload):
    # Validates the same 32-operation, non-nested batch accepted by the host.
    inputs = binding_inputs('plan_patch',{'stage':stage,'payload':payload})
    if not inputs:return []
    from .orchestrator import _resolve_slot_character_flexible
    operations = (payload.get('operations') or payload.get('ops')) if stage=='batch' else [
        {'stage':stage,'payload':payload}]
    found=set()
    visited=0

    def count():
        nonlocal visited
        visited+=1
        if visited>10000:raise ValueError('本次角色采用输入超过结构校验上限')

    def collect(spec):
        count()
        if isinstance(spec,list):
            for item in spec:collect(item)
            return
        if isinstance(spec,dict):
            # These are compiler input branches, not flags read from a catalog
            # manifest. A raw catalog manifest always goes through its loader.
            if any(spec.get(key) for key in ('upload_id','upload_ids','local_path')):return
            token=str(spec.get('research_img') or spec.get('ref_token') or '').strip()
            if token.startswith('research_img:'):return
            if any(spec.get(key) for key in ('adhoc','is_adhoc','text_only')):return
            if set(spec)=={'name','appearance'} and str(spec.get('appearance') or '').strip():return
            identity=next((spec[key] for key in ('pack_id','id','ref_token','character','name') if spec.get(key)),None)
            if identity is None:return
            spec={'pack_id':identity,**{key:spec[key] for key in
                ('variant','variant_id','view','view_id','view_path') if key in spec}}
            token=str(identity).strip()
        elif isinstance(spec,str):
            spec=spec.strip()
            token=spec
        else:return
        if not token or token.startswith(('upload:','research_img:','adhoc:','text:','file:','/')):return
        parts=[part.strip() for part in token.split(',') if part.strip()]
        if parts and all(part.startswith(('upload:','file:','/')) or re.fullmatch(r'upl_[0-9a-f]{8,16}',part,re.I)
                         for part in parts):return
        for character in _resolve_slot_character_flexible(spec):
            if character.get('schema_version')!='template.character/v2':continue
            locked=character.get('_locked_view') or {}
            variant=character.get('active_variant_id') or locked.get('variant_id') or 'default'
            found.add('char:'+character['pack_id']+'#'+str(variant))
            if len(found)>MAX_PACKS:raise ValueError('本次采用的角色及造型超过 64 个')

    def explicit(value):
        count()
        if isinstance(value,dict):
            for key,child in value.items():
                if key not in SKIP_KEYS:explicit(child)
        elif isinstance(value,list):
            for child in value:explicit(child)
        elif isinstance(value,str) and value.strip().startswith('char:'):
            collect(value)

    for operation in operations:
        if operation['stage'] in NON_BINDING_STAGES:continue
        data=operation.get('payload') or {}
        if not isinstance(data,dict):raise ValueError('计划补丁 payload 必须是对象')
        explicit(data)
        for field in ('slots','cast'):
            values=data.get(field)
            if isinstance(values,dict):
                for spec in values.values():collect(spec)
            elif isinstance(values,list):collect(values)
        for field in ('characters','character','add_characters'):
            if field in data:collect(data[field])
        for segment in data.get('segments') or []:
            count()
            if not isinstance(segment,dict):continue
            slots=segment.get('slots')
            if isinstance(slots,dict):
                for spec in slots.values():collect(spec)
            if isinstance(segment.get('custom_refs'),list):collect(segment['custom_refs'])
        if operation['stage']=='character_view':
            pack=data.get('pack_id') or data.get('character_id')
            if pack:collect({'pack_id':pack,**{key:data[key] for key in
                ('variant','variant_id','view','view_id','view_path') if key in data}})
    return sorted(found)
