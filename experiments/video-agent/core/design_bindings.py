"""Shot visibility and design binding decisions for the existing plan compiler."""
from copy import deepcopy
import re


def resolve_slots(rows, bindings, order=None):
    """Only unambiguous names may select a pinned slot. Never turn unknown labels into all cast."""
    if not bindings:
        return rows
    keys = list(bindings) if order is None else order
    folded, names = {}, {}
    for key, entries in bindings.items():
        folded.setdefault(key.strip().casefold(), set()).add(key)
        for entry in entries:
            for field in ('name','canonical_name'):
                token = str(entry.get(field) or '').strip().casefold()
                if token:
                    names.setdefault(token,set()).add(key)
    result = []
    for row in rows:
        if 'present_slots' not in row:
            result.append(row)
            continue
        labels = row['present_slots']
        if not isinstance(labels,list) or len(labels) > 24:
            raise ValueError('present_slots 须为最多 24 个出镜槽位名的列表')
        mapped = []
        for label in labels:
            if not isinstance(label,str) or not label.strip():
                raise ValueError('present_slots 出镜槽位名不能为空')
            token = label.strip().casefold()
            choices = {label} if label in bindings else folded.get(token) or names.get(token)
            if not choices and (alias := re.fullmatch(r'(?:slot_lead|lead|slot)_([abc])', token)):
                position = ord(alias[1]) - ord('a')
                if position < len(keys) and keys[position] in bindings:
                    choices = {keys[position]}
            if not choices:
                raise ValueError('present_slots 引用未绑定的角色槽位，请使用确切的槽位名')
            if len(choices) != 1:
                raise ValueError('present_slots 中有重名角色，请使用确切的槽位名')
            key, = choices
            if key not in mapped:
                mapped.append(key)
        result.append(dict(row,present_slots=mapped))
    return result


def packs(design):
    ids = set(design.get('replaces_pack_ids') or [])
    if design.get('replaces_pack_id'):
        ids.add(design['replaces_pack_id'])
    return ids


def shared_design(design):
    # Only the compiler's legacy world style has a known global character identity.
    # A list covering every existing shot does not imply consent to inherit it.
    pid = design.get('replaces_pack_id')
    legacy_style = bool(pid and design.get('design_id') == f'design_style_{pid}'
                        and design.get('role_tag') == '角色转绘')
    return design.get('bind_to_shots_all', legacy_style) is True


def visible(design, present):
    targets = packs(design)
    return present is None or not targets or bool(targets.intersection(present))


def matching_shots(state, design):
    return [s['shot_id'] for s in state['video_shots']
            if s.get('shot_state') == 'generate' and visible(design, s.get('present_pack_ids'))]


def inherit(state, present):
    return (d for d in state.get('design_image_stage', [])
            if d.get('enabled', True) and shared_design(d) and visible(d, present))


def track(design, sid, attached):
    bound = design.setdefault('bind_to_shots', [])
    if attached and sid not in bound:
        bound.append(sid)
    elif not attached and sid in bound:
        bound.remove(sid)
    design['shot_id'] = bound[0] if len(bound) == 1 else None


def cast_bindings(state):
    """Prefer the run's exact slot metadata. Never resolve a new catalog version."""
    bindings = deepcopy(state.get('storyboard_slot_bindings') or {})
    for shot in state['video_shots']:
        for key, entries in (shot.get('shot_spec') or {}).get('slot_bindings', {}).items():
            if key in bindings and bindings[key] != entries:
                raise ValueError('原方案存在不同的槽位绑定，须明确映射后再替换分镜：' + key)
            bindings[key] = deepcopy(entries)
    fallback = {}
    for char in state.get('bound_characters', []):
        for key in char.get('slot_ids') or [char.get('slot_id')]:
            if key and key not in bindings:
                fallback.setdefault(key, []).append({'pack_id':char['pack_id'], 'name':char.get('canonical_name'),
                    'features':char.get('appearance_features') or '', 'proportions':char.get('absolute_proportions') or ''})
    bindings.update(fallback)
    if len(bindings) > 24:
        raise ValueError('原方案角色槽位数量超过上限')
    return bindings


def select(bindings, slots):
    if (not isinstance(slots, list) or len(slots) > 24
            or any(not isinstance(slot, str) or slot not in bindings for slot in slots)
            or len(slots) != len(set(slots))):
        raise ValueError('分镜出镜槽位须为已绑定且不重复的槽位名列表')
    chosen = {key:deepcopy(bindings[key]) for key in slots}
    return chosen, sorted({entry['pack_id'] for entries in chosen.values() for entry in entries})


def present_packs(state, item, explicit, refs):
    selected = {r.get('pack_id') or r.get('replaces_pack_id') for r in refs}
    selected.discard(None)
    requested = item.get('present_pack_ids')
    if 'present_slots' in item:
        _, ids = select(cast_bindings(state), item['present_slots'])
        if requested is not None and requested != ids:
            raise ValueError('新增分镜的出镜角色与槽位不一致')
        requested = ids
    if requested is None:
        return sorted(selected) if explicit else None
    known = {char['pack_id'] for char in state.get('bound_characters', [])}
    if (not isinstance(requested, list) or len(requested) > len(known)
            or any(not isinstance(pid, str) or pid not in known for pid in requested)
            or len(set(requested)) != len(requested) or (explicit and not set(requested) <= selected)):
        raise ValueError('新增分镜的出镜角色须来自本次绑定且不重复')
    return sorted(requested)
