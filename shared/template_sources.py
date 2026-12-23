"""Resolve host-compiled selections against the current turn's pinned library.

prepare reads only the leased package view, outside SQL. resolve performs only
bounded reads under the caller's conversation/lease fence. A package reference
is never a member reference or permission to send the package to a provider.
"""
from dataclasses import dataclass, replace
import json
from pathlib import Path, PurePosixPath
import re

from . import catalog_selection, db, library_paths, materials
from .objects import REPOSITORY, digest
from .runtime_config import value


@dataclass(frozen=True, slots=True, repr=False)
class Source:
    path: Path
    kind: str
    item_id: int
    item_version: int
    relative_path: str
    sha256: str
    size: int
    entity_id: str
    slug: str
    package_sha256: str
    token: str | None
    package_ref: dict | None = None


def _require(ok):
    if not ok:
        raise ValueError('无法核实方案选中的素材与模板版本，请核对原方案的角色造型和镜头')


def _member(root, name):
    _require(type(name) is str and 0 < len(name) <= 4096)
    key = PurePosixPath(name)
    _require(key.parts and not key.is_absolute() and key.as_posix() == name
             and not any(p.startswith('.') for p in key.parts)
             and '\\' not in name and not any(ord(c) < 32 for c in name))
    path = root / key
    _require(path.resolve(strict=True) == path and path.is_file())
    return path


def _metadata(path, limit):
    _require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit)
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    _require(len(data) <= limit)
    result = json.loads(data)
    _require(type(result) is dict)
    return result


def _package(view, aliases, group, local):
    # A logical name locates a candidate only. Manifest identity, shot or
    # selected variant, package content hash and SQL grants are all required.
    _require(type(local) is str and len(local) <= 8192)
    path = Path(local)
    for alias, root in aliases.items():
        if not alias.startswith(group + '/'):
            continue
        for base in (view / alias, root, Path(REPOSITORY) / 'templates' / alias):
            if not path.is_relative_to(base):
                continue
            marker = _metadata(root / '.package.json', 4096)
            item, version, sha = (marker[k] for k in ('item_id','item_version','content_sha256'))
            _require(type(item) is int and item > 0 and type(version) is int and version > 0
                     and re.fullmatch('[a-f0-9]{64}', sha)
                     and root.name == f'{version}-{sha}' and root.parent.name == str(item))
            manifest = _metadata(_member(root, 'manifest.json'), value('LIBRARY_METADATA_BYTES'))
            return root, alias.split('/')[1], item, version, sha, manifest, path.relative_to(base).as_posix()
    raise ValueError('当前任务尚未绑定该素材包，请核对素材版本')


def _image(manifest, name, image, cast):
    pack = image['pack_id']
    _require(manifest['schema_version'] == 'template.character/v2' and manifest['pack_id'] == pack
             and image['path'] == name and not any(image.get(k) for k in ('stage_ref','asset_id','upload_id')))
    variant = image.get('variant_id') or 'default'
    selected = [person for person in cast if person.get('pack_id') == pack
                and person.get('catalog_ref_token')
                and catalog_selection.parse(person['catalog_ref_token']) == (pack, variant)
                and person.get('selected_view_path') in (None, '', name)]
    _require(selected)
    source = manifest
    if variant != 'default':
        source, = [row for row in manifest['style_variants'] if row['variant_id'] == variant]
    _require(any(v.get('path') == name for v in source['views']))
    return pack, selected[0]['catalog_ref_token']


def _video(root, manifest, name, state, shot_id):
    blueprint = state['blueprint_id']
    _require(manifest['schema_version'] == 'template.blueprint/v3' and manifest['blueprint_id'] == blueprint)
    variant = manifest['variants'][state['variant_id']]
    _require(type(variant['shot_ids']) is list and shot_id in variant['shot_ids'])
    shots = _metadata(_member(root, manifest['files']['shots']), value('LIBRARY_METADATA_BYTES'))
    _require(shots.get('blueprint_id', blueprint) == blueprint)
    row, = [r for r in shots['shots'] if r['shot_id'] == shot_id]
    _require((row.get('clip_path') or row.get('source_clip_path')) == name)
    return blueprint, None


def prepare(state, shot_id):
    """Return original images in authored order followed by the selected clip."""
    try:
        _require(value('LIBRARY_SYNC_ENABLED') and type(shot_id) is str and shot_id)
        rows = state['video_shots']
        _require(type(rows) is list and len(rows) <= value('GENERATION_SCOPE_TARGET_LIMIT'))
        shot, = [r for r in rows if r['shot_id'] == shot_id]
        images = shot.get('ref_images', [])
        cast = state.get('bound_characters', [])
        _require(type(images) is list and len(images) <= catalog_selection.MAX_PACKS
                 and type(cast) is list and len(cast) <= catalog_selection.MAX_PACKS)
        view = library_paths.current()
        aliases = {alias: (view / alias).resolve(strict=True)
                   for alias in library_paths.package_aliases(view).values() if alias.count('/') == 1}
        inputs = [('image','characters',img['local_path'],img) for img in images]
        if shot.get('source_clip_local') or shot.get('source_clip_asset_id'):
            inputs.append(('video','blueprints',shot['source_clip_local'],None))
        _require(inputs)
        sources = []
        remaining = value('MAX_UPLOAD_BYTES')
        for kind, group, local, image in inputs:
            root, slug, item, version, sha, manifest, name = _package(view, aliases, group, local)
            entity, token = (_image(manifest, name, image, cast) if kind == 'image' else
                             _video(root, manifest, name, state, shot_id))
            path = _member(root, name)
            size = path.stat().st_size
            _require(0 < size <= remaining)
            remaining -= size
            obj = digest(path)
            _require(obj['size'] == size)
            sources.append(Source(path, kind, item, version, name, obj['sha256'], size, entity, slug, sha, token))
        return tuple(sources)
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RuntimeError) as error:
        raise ValueError('无法核实已选镜头和角色的素材原件，请核对方案与素材库版本') from error


def resolve(cur, cid, turn, prepared):
    """Revalidate a prepare result while holding the parent lock. No disk access."""
    _require(type(prepared) is tuple and 0 < len(prepared) <= catalog_selection.MAX_PACKS + 1
             and all(type(s) is Source for s in prepared))
    catalog_selection.require_tokens(cur, cid, sorted({s.token for s in prepared if s.token}))
    items = sorted({s.item_id for s in prepared})
    marks = ','.join(['%s'] * len(items))
    cur.execute(f"""SELECT t.item_id,t.item_version,i.entity_id,i.slug,i.kind,v.content_sha256,
                           JSON_EXTRACT(v.descriptor,'$.package_ref') AS package_ref
                    FROM material_task_refs t FORCE INDEX(uk_material_task_ref)
                    JOIN conversation_material_refs c ON c.conversation_id=t.conversation_id
                      AND c.item_id=t.item_id AND c.item_version=t.item_version AND c.is_deleted=0
                    JOIN material_items i ON i.id=t.item_id AND i.is_deleted=0
                    JOIN material_item_versions v ON v.item_id=t.item_id AND v.item_version=t.item_version
                      AND v.is_deleted=0
                    WHERE t.ref_type='turn' AND t.task_id=%s AND t.conversation_id=%s
                      AND t.item_id IN ({marks}) AND t.active=1 AND t.is_deleted=0
                      AND NOT EXISTS (SELECT 1 FROM material_revocations r WHERE r.item_id=t.item_id
                        AND (r.item_version IS NULL OR r.item_version=t.item_version) AND r.is_deleted=0)
                    ORDER BY t.item_id,t.item_version LIMIT %s""", (turn,cid,*items,len(items)+1))
    rows = cur.fetchall()
    by_id = {r['item_id']:r for r in rows}
    _require(len(rows) == len(items) and set(by_id) == set(items))
    result = []
    for s in prepared:
        row = by_id[s.item_id]
        ref = materials.private_ref(db.decode(row['package_ref']))
        _require(row['kind'] == ('character' if s.kind == 'image' else 'blueprint')
                 and row['item_version'] == s.item_version and row['entity_id'] == s.entity_id
                 and row['slug'] == s.slug and row['content_sha256'] == s.package_sha256 == ref['sha256'])
        result.append(replace(s, package_ref=ref))
    return tuple(result)
