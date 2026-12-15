"""V6 template release: read-only inspect, local prepare, offline SQL/object apply.

Only reviewed existing identities are updated. Archived items stay archived.
No provider calls, old package replacement, conversation rebinding or Milvus writes.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import hashlib
import json
from itertools import islice
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.migrate_v6_source_data import (
    MAX_FILES, MAX_JSON_BYTES, MAX_PACKAGE_BYTES, digest, package_inventory, read_json,
)
from shared import db, maintenance, materials

SOURCE_COMMIT = '80c7105c79b6a9b68cd95278413183d276d0e36d'
EXPECTED_PACKAGES = 23
FIELDS = ('id,item_key,kind,slug,entity_id,current_version,owner_id,package_ref,'
          'is_deleted,revision,mtime')


def sha_file(path):
    sha = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024), b''):
            sha.update(block)
    return sha.hexdigest()


def identities(source):
    entries = list(islice(source.iterdir(),101))
    if len(entries) > 100:
        raise ValueError('Template root exceeds directory bound')
    result = []
    for folder in sorted(entries):
        if (folder / 'manifest.json').is_file():
            manifest = read_json(folder / 'manifest.json')
            result.append({'folder':materials.identifier(folder.name),
                           'entity_id':materials.identifier(manifest['blueprint_id'])})
    if len(result) != EXPECTED_PACKAGES or len({row['entity_id'] for row in result}) != len(result):
        raise ValueError('Expected exactly 23 distinct reviewed source templates')
    return result


def normalize_row(row):
    result = {key:row[key] for key in FIELDS.split(',')}
    result['package_ref'] = db.decode(result['package_ref'])
    result['mtime'] = str(result['mtime'])
    return result


def inspect_current(source_ids):
    """Two bounded unique-index lookups, including archived identities."""
    if len(source_ids) != EXPECTED_PACKAGES:
        raise ValueError('Expected 23 template identities')
    marks = ','.join(['%s']*len(source_ids))
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cur.execute('SET TRANSACTION READ ONLY')
        cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
        cur.execute("SELECT current_revision,item_count,kind_counts FROM material_release_state "
                    "WHERE scope_key='global' AND is_deleted=0")
        release = cur.fetchone()
        rows = []
        for column,index,values in (
                ('slug','uk_material_slug',[row['folder'] for row in source_ids]),
                ('entity_id','uk_material_entity',[row['entity_id'] for row in source_ids])):
            cur.execute('SELECT '+FIELDS+' FROM material_items FORCE INDEX('+index+") WHERE kind='blueprint' AND "+
                        column+' IN ('+marks+') LIMIT 46',values)
            rows.extend(cur.fetchall())
        connection.rollback()
    if not release:
        raise ValueError('Material release authority is missing')
    return {'format':'v6.material-mapping/v1','source':source_ids,
            'release':{**release,'kind_counts':db.decode(release['kind_counts'])},
            'current':[normalize_row(row) for row in {row['id']:row for row in rows}.values()]}


def exact_mapping(source_ids, mapping):
    if mapping['source'] != source_ids or len(mapping['current']) > EXPECTED_PACKAGES*2:
        raise ValueError('Mapping does not match the reviewed source corpus')
    result = {}
    for source in source_ids:
        hits = [row for row in mapping['current'] if row['slug'] == source['folder'] or row['entity_id'] == source['entity_id']]
        if (len(hits) != 1 or hits[0]['kind'] != 'blueprint'
                or (hits[0]['slug'],hits[0]['entity_id']) != (source['folder'],source['entity_id'])):
            raise ValueError('Missing or conflicting existing template identity: '+source['folder'])
        result[source['folder']] = normalize_row(hits[0])
    return result


def deterministic_archive(source, destination):
    """Normalize ZIP timestamps/modes; repeated preparation gives identical bytes."""
    with zipfile.ZipFile(source) as incoming, zipfile.ZipFile(destination,'w',compression=zipfile.ZIP_DEFLATED,
                                                            compresslevel=1) as outgoing:
        entries = incoming.infolist()
        if len(entries) > MAX_FILES+1:
            raise ValueError('Prepared ZIP exceeds entry bound')
        for entry in sorted(entries,key=lambda item:item.filename):
            info = zipfile.ZipInfo(entry.filename,date_time=(1980,1,1,0,0,0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            with incoming.open(entry) as source_file, outgoing.open(info,'w',force_zip64=True) as target:
                shutil.copyfileobj(source_file,target,1024*1024)


def prepare(source, output, mapping, validation_report):
    """Local packaging only; no SQL writes or remote object uploads."""
    from core import loader
    from shared.storage_budget import require_space
    source,output = source.resolve(),output.resolve()
    if output.exists() or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('Prepared output must be a new separate directory')
    source_ids = identities(source)
    expected = exact_mapping(source_ids,mapping)
    if not validation_report.get('ready') or len(validation_report.get('packages') or []) != EXPECTED_PACKAGES:
        raise ValueError('All 23 packages require a successful reviewed conversion report')
    reports = {row['folder']:row for row in validation_report['packages']}
    output.parent.mkdir(parents=True,exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        work = Path(temporary)
        candidate = work/'candidate'
        candidate.mkdir()
        for source_id in source_ids:
            slug = source_id['folder']
            folder = source/slug
            inventory = package_inventory(folder)
            source_digest = digest(inventory)
            if reports.get(slug,{}).get('candidate_digest') != source_digest:
                raise ValueError('Source candidate differs from reviewed inventory: '+slug)
            loader.load_blueprint(str(folder))
            require_space(output.parent,3*sum(item['size'] for item in inventory.values()))
            archive = work/'source.zip'
            descriptor = materials.package_folder(folder,archive,slug=slug)
            if descriptor['kind'] != 'blueprint' or descriptor['entity_id'] != source_id['entity_id']:
                raise ValueError('Prepared package identity mismatch')
            target = candidate/(slug+'.zip')
            deterministic_archive(archive,target)
            archive.unlink()
            if digest(package_inventory(folder)) != source_digest:
                raise ValueError('Source changed while preparing immutable ZIP: '+slug)
            preview = None
            covers = [name for name in inventory if Path(name).suffix.lower() in {'.jpg','.jpeg','.png','.webp'}]
            covers.sort(key=lambda name:('cover' not in Path(name).name and 'three_view' not in Path(name).name,
                                         len(Path(name).parts),name))
            from shared.runtime_config import value
            if covers and inventory[covers[0]]['size'] <= value('LIBRARY_PREVIEW_BYTES'):
                name = covers[0]
                preview_name = slug+'.preview'+Path(name).suffix.lower()
                shutil.copyfile(folder/name,candidate/preview_name)
                preview = {'path':preview_name,**inventory[name],
                           'media_type':{'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp'}[Path(name).suffix.lower()]}
            rows.append({'source_folder':slug,'source_digest':source_digest,'expected':expected[slug],
                         'action':'preserved_archived' if expected[slug]['is_deleted'] else 'publish',
                         'archive':{'path':target.name,'size':target.stat().st_size,'sha256':sha_file(target)},
                         'preview':preview,'descriptor':descriptor})
        plan = {'format':'v6.material-release/v1','source_commit':SOURCE_COMMIT,
                'expected_release_revision':mapping['release']['current_revision'],'packages':rows}
        plan['plan_sha256'] = digest(plan)
        encoded = json.dumps(plan,ensure_ascii=False,indent=2)
        if len(encoded.encode()) > MAX_JSON_BYTES:
            raise ValueError('Prepared release plan exceeds byte bound')
        (candidate/'plan.json').write_text(encoded)
        candidate.rename(output)
    return plan


def validate_plan(plan, folder):
    if (plan.get('format') != 'v6.material-release/v1' or plan.get('source_commit') != SOURCE_COMMIT
            or len(plan.get('packages') or []) != EXPECTED_PACKAGES
            or plan.get('plan_sha256') != digest({key:val for key,val in plan.items() if key != 'plan_sha256'})):
        raise ValueError('Prepared material release plan is invalid or modified')
    if (not isinstance(plan.get('expected_release_revision'),int)
            or isinstance(plan['expected_release_revision'],bool) or plan['expected_release_revision'] < 0):
        raise ValueError('Prepared release revision must be a nonnegative integer')
    seen = set()
    seen_ids = set()
    for item in plan['packages']:
        old,descriptor = item['expected'],item['descriptor']
        identity = (descriptor['kind'],descriptor['slug'],descriptor['entity_id'])
        if (identity in seen or old['id'] in seen_ids
                or identity != (old['kind'],old['slug'],old['entity_id']) or descriptor['kind'] != 'blueprint'):
            raise ValueError('Prepared release identity differs from existing item')
        seen.add(identity)
        seen_ids.add(old['id'])
        if item['action'] != ('preserved_archived' if old['is_deleted'] else 'publish'):
            raise ValueError('Archived source identity may not be revived')
        for part in (item['archive'],item['preview']):
            if part is None:continue
            path = folder / part['path']
            if (Path(part['path']).name != part['path'] or path.is_symlink()
                    or part['size'] > MAX_PACKAGE_BYTES or path.stat().st_size != part['size']
                    or sha_file(path) != part['sha256']):
                raise ValueError('Prepared immutable object has changed')


def read_rows(cur, plan):
    ids = [item['expected']['id'] for item in plan['packages']]
    cur.execute('SELECT '+FIELDS+' FROM material_items WHERE id IN ('+','.join(['%s']*len(ids))+') LIMIT 23',ids)
    return {row['id']:normalize_row(row) for row in cur.fetchall()}


def preflight(plan):
    """Validate full prefix on every restart; never adopt an unrelated new release."""
    maintenance.require_offline()
    with db.tx() as cur:
        release = materials.lock_state(cur)
        current = read_rows(cur,plan)
    pending, completed = [], []
    expected_revision = plan['expected_release_revision']
    found_pending = False
    for item in plan['packages']:
        old = item['expected']
        row = current.get(old['id'])
        if row is None:
            raise ValueError('Expected existing material row is missing')
        if item['action'] == 'preserved_archived':
            if row != old:raise ValueError('Archived material identity changed')
            continue
        target_sha = item['archive']['sha256']
        if old['package_ref'].get('sha256') == target_sha:
            if row != old:raise ValueError('Unchanged package identity changed')
            continue
        if row == old:
            found_pending = True
            pending.append(item)
            continue
        identity = ('id','item_key','kind','slug','entity_id','owner_id','is_deleted')
        if (found_pending or any(row[key] != old[key] for key in identity)
                or row['current_version'] != old['current_version']+1
                or row['revision'] != expected_revision+1
                or row['package_ref'].get('sha256') != target_sha):
            raise ValueError('Current material changed outside this exact release plan')
        expected_revision += 1
        completed.append(item)
    if release != expected_revision:
        raise ValueError('Global material revision changed; offline release CAS rejected')
    return release,pending,completed


def upload_candidate(item, folder, store):
    """Object writes occur outside every SQL transaction."""
    descriptor = deepcopy(item['descriptor'])
    descriptor['package_ref'] = store.put(folder/item['archive']['path'])
    if descriptor['package_ref'].get('sha256') != item['archive']['sha256']:
        raise ValueError('Uploaded package digest mismatch')
    descriptor['preview_ref'] = None
    if item['preview']:
        descriptor['preview_ref'] = {'ref':store.put(folder/item['preview']['path']),
                                     'media_type':item['preview']['media_type']}
    return descriptor


def commit_one(plan_item, descriptor, expected_revision):
    maintenance.require_offline()
    old = plan_item['expected']
    with db.tx() as cur:
        if materials.lock_state(cur) != expected_revision:
            raise ValueError('Global material revision changed before publish')
        cur.execute('SELECT '+FIELDS+' FROM material_items WHERE id=%s FOR UPDATE',(old['id'],))
        row = cur.fetchone()
        if not row or normalize_row(row) != old:
            raise ValueError('Material identity/version CAS changed before publish')
        # Offline maintenance authority permits updating system-managed corpus,
        # but publish_item still preserves item_key, owner, ctime and old versions.
        result = materials.publish_item(descriptor,None,bootstrap=True,cur=cur,revision=expected_revision+1)
        materials.record_release(cur,expected_revision+1)
    return result


def apply(plan, folder, store):
    maintenance.require_offline()
    validate_plan(plan,folder)
    release,pending,completed = preflight(plan)
    published = []
    for item in pending:
        maintenance.require_offline()
        descriptor = upload_candidate(item,folder,store)
        published.append(commit_one(item,descriptor,release))
        release += 1
    # Recheck all 23 identities and release sequence, including resumed work.
    final_release,left,done = preflight(plan)
    if left:raise RuntimeError('Material release verification found unpublished items')
    return {'validated':len(plan['packages']), 'published':len(published), 'already_published':len(completed),
            'preserved_archived':sum(item['action']=='preserved_archived' for item in plan['packages']),
            'release_revision':final_release,'plan_sha256':plan['plan_sha256']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command',required=True)
    inspect = sub.add_parser('inspect',help='Read-only exact SQL mapping; private local output')
    inspect.add_argument('--source',type=Path,required=True)
    inspect.add_argument('--output',type=Path,required=True)
    prep = sub.add_parser('prepare',help='Validate and package locally; no object uploads or SQL writes')
    for name in ('source','mapping','validation-report','output'):
        prep.add_argument('--'+name,type=Path,required=True)
    publish = sub.add_parser('apply',help='Stopped writers, full backup, immutable object upload and SQL CAS release')
    publish.add_argument('--prepared',type=Path,required=True)
    publish.add_argument('--backup-dir',type=Path,required=True)
    publish.add_argument('--report',type=Path,required=True)
    args = parser.parse_args()
    if args.command == 'inspect':
        result = inspect_current(identities(args.source))
        with args.output.open('x') as stream:json.dump(result,stream,ensure_ascii=False,indent=2)
    elif args.command == 'prepare':
        result = prepare(args.source,args.output,read_json(args.mapping),read_json(args.validation_report))
    else:
        from scripts.migrate_v6_source_data import assert_quiescent
        if args.report.exists():
            raise ValueError('Publication report must use a new path')
        plan = read_json(args.prepared/'plan.json')
        validate_plan(plan,args.prepared)
        with maintenance.offline():
            assert_quiescent()
            preflight(plan)
            maintenance.snapshot(args.backup_dir)
            result = apply(plan,args.prepared,materials.store())
        with args.report.open('x') as stream:json.dump(result,stream,ensure_ascii=False,indent=2)
    print(json.dumps({'command':args.command,'packages':len(result.get('packages',result.get('source',[]))),
                      **{key:result[key] for key in ('validated','published','already_published','preserved_archived','release_revision','plan_sha256') if key in result}}))


if __name__ == '__main__':
    main()
