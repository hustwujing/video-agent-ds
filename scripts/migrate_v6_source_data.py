"""Offline V6 conversion; no provider calls or regenerated media.

blueprints/run write candidate copies only. apply-receipts writes immutable
objects and SQL under maintenance.offline after a complete database snapshot.
Conversion never grants permission to resume paid work.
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
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import loader, orchestrator

MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_FILES = 10000
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
MAX_PACKAGES = 1000
MAX_TARGETS = 100
MAX_TAKES = 10000
CREATIVE_DOC_DIGEST_SQL = (
    'CASE WHEN OCTET_LENGTH(script_doc)<=49152 THEN '
    'SHA2(CAST(script_doc AS CHAR CHARACTER SET utf8mb4),256) ELSE NULL END AS script_sha256')
CREATIVE_EVIDENCE_SQL = (
    'SELECT conversation_id,run_id,plan_version,content_hash,mtime,' + CREATIVE_DOC_DIGEST_SQL + ','
    'OCTET_LENGTH(script_doc) AS script_bytes,'
    'CASE WHEN OCTET_LENGTH(script_doc)<=49152 THEN script_doc ELSE NULL END AS script_doc '
    'FROM creative_plans WHERE conversation_id IN ({marks}) AND is_deleted=0 LIMIT %s')


def read_json(path):
    if path.stat().st_size > MAX_JSON_BYTES:
        raise ValueError('JSON exceeds migration byte bound')
    return json.loads(path.read_text(encoding='utf-8'))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def convert_run_state(state, attempts, *, conversation_id, owner_id,
                      source_ruleset, source_schema):
    """Convert one explicitly identified historical format without recreating inputs.

    attempts must be a bounded, owner/conversation-scoped export of the original
    provider ledger. An unmatched paid Take blocks migration; local imported
    Takes without task_id are retained, never assigned a fabricated paid identity.
    """
    if state.get('schema_version') != source_schema or state.get('shooting_ruleset') != source_ruleset:
        raise ValueError('Source run protocol does not match reviewed migration plan')
    if len(attempts) > MAX_TAKES:
        raise ValueError('Provider attempt export exceeds migration bound')
    index = {}
    for row in attempts:
        if row.get('conversation_id') != conversation_id or row.get('owner_id') != owner_id:
            raise ValueError('Provider attempt owner/conversation mismatch')
        if row.get('state') != 'completed' or not row.get('task_id'):
            continue
        key = (row.get('kind'), row.get('item_id'), row['task_id'])
        index.setdefault(key, set()).add(row.get('job_id'))
    result = deepcopy(state)
    count = 0
    for group, kind, key in (('video_shots', 'video', 'shot_id'),
                              ('design_image_stage', 'image', 'design_id')):
        items = result.get(group, [])
        if not isinstance(items, list) or len(items) > MAX_TARGETS:
            raise ValueError('Run targets exceed migration bound')
        for item in items:
            for take in item.get('takes', []):
                count += 1
                if count > MAX_TAKES:
                    raise ValueError('Run Takes exceed migration bound')
                task = take.get('task_id')
                if not task:
                    if take.get('media_job_id'):
                        raise ValueError('Marked paid Take has no original task identity')
                    continue
                jobs = index.get((kind, item[key], task), set())
                if len(jobs) != 1 or not next(iter(jobs), None):
                    raise ValueError('Paid Take lacks unique original completed provider evidence')
                job = next(iter(jobs))
                if take.get('media_job_id') not in (None, '', job):
                    raise ValueError('Existing Take media_job_id conflicts with original provider evidence')
                take['media_job_id'] = job
    target = (orchestrator.RUN_STATE_SCHEMA, orchestrator.SHOOTING_RULESET)
    protocol_changed = (source_schema, source_ruleset) != target
    result['schema_version'], result['shooting_ruleset'] = target
    if protocol_changed:
        # Retain prior authorization verbatim as historical evidence, never mint consent.
        history = result.setdefault('v6_migration_history', [])
        if len(history) >= 10:
            raise ValueError('Migration history bound exceeded')
        history.append({'source_sha256': digest(state), 'source_schema': source_schema,
                        'source_ruleset': source_ruleset,
                        'generation_auth': deepcopy(result.get('generation_auth'))})
        auth = result.get('generation_auth')
        if isinstance(auth, dict):
            auth['stale'] = True
            for entry in (auth.get('scopes') or {}).values():
                if isinstance(entry, dict):
                    entry['stale'] = True
        result['v6_requires_confirmation'] = True
    return result


def package_inventory(folder):
    files = {}
    size = 0
    entries = 0
    for path in folder.rglob('*'):
        entries += 1
        if entries > MAX_FILES:
            raise ValueError('Package tree exceeds migration entry bound')
        if path.is_symlink():
            raise ValueError('Package symlinks are forbidden')
        if not path.is_file():
            continue
        size += path.stat().st_size
        if len(files) >= MAX_FILES or size > MAX_PACKAGE_BYTES:
            raise ValueError('Package exceeds migration resource bound')
        sha = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                sha.update(block)
        files[path.relative_to(folder).as_posix()] = {'size': path.stat().st_size, 'sha256': sha.hexdigest()}
    return files


def prepare_blueprints(source, output):
    """Validate every declared package, preserving exact creative content and media.

    The only automatic conversion is an unambiguous standard file declaration;
    missing creative declarations are returned as blockers, never invented.
    """
    source, output = source.resolve(), output.resolve()
    if output == source or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('Source and candidate output must be separate trees')
    if output.exists():
        raise ValueError('Candidate output must not exist')
    output.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    seen = set()
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        candidate = Path(temporary) / 'candidate'
        candidate.mkdir()
        folders = list(islice(source.iterdir(), MAX_PACKAGES + 1))
        if len(folders) > MAX_PACKAGES:
            raise ValueError('Source directory exceeds migration entry bound')
        for folder in sorted(folders):
            if not (folder / 'manifest.json').is_file():
                continue
            if len(rows) >= MAX_PACKAGES:
                raise ValueError('Blueprint count exceeds migration bound')
            before = package_inventory(folder)
            row = {'folder': folder.name, 'source_digest': digest(before), 'errors': []}
            rows.append(row)
            dest = candidate / folder.name
            shutil.copytree(folder, dest)
            try:
                manifest = read_json(dest / 'manifest.json')
                bid = manifest['blueprint_id']
                if bid in seen:
                    raise ValueError('Duplicate blueprint identity')
                seen.add(bid)
                row['blueprint_id'] = bid
                files = manifest.setdefault('files', {})
                for key, names in {'playbook': ('PLAYBOOK.md', 'README.md'),
                                   'shots': ('shots.json',), 'beats': ('beats.json',),
                                   'world_assets': ('world_assets.json',),
                                   'prompts': ('prompts.json',), 'timeline': ('timeline.json',)}.items():
                    if key in files:
                        continue
                    available = [name for name in names if (dest / name).is_file()]
                    if len(available) > 1:
                        raise ValueError('Ambiguous file declaration: ' + key)
                    if available:
                        files[key] = available[0]
                (dest / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n')
                bp = loader.load_blueprint(str(dest))
                shots = bp['shots']
                if not shots or len(shots) > MAX_TARGETS:
                    raise ValueError('Loaded shot count outside HOST bound')
                row['shots'] = len(shots)
                row['candidate_digest'] = digest(package_inventory(dest))
            except (ValueError, KeyError, TypeError, FileNotFoundError) as exc:
                row['errors'].append(str(exc))
        report = {'format': 'v6.source-candidates/v1', 'packages': rows,
                  'ready': bool(rows) and not any(row['errors'] for row in rows)}
        (candidate / 'migration-report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
        candidate.rename(output)
    return report


def assert_quiescent():
    from shared import db, maintenance
    maintenance.require_offline()
    with db.tx() as cur:
        for table in ('turns', 'media_jobs'):
            cur.execute(f"SELECT id FROM {table} WHERE status IN ('queued','running') AND is_deleted=0 LIMIT 1")
            if cur.fetchone():
                raise RuntimeError('Active work blocks offline receipt conversion: ' + table)
        cur.execute("SELECT pk_id FROM provider_attempts WHERE state IN ('submitting','accepted','unknown') "
                    "AND is_deleted=0 LIMIT 1")
        if cur.fetchone():
            raise RuntimeError('Unresolved provider identity blocks offline receipt conversion')
        cur.execute("SELECT id FROM conversations WHERE lease IS NOT NULL AND lease_until>NOW(6) "
                    "AND is_deleted=0 LIMIT 1")
        if cur.fetchone():
            raise RuntimeError('Active conversation lease blocks offline receipt conversion')


def receipt_evidence(conversations):
    """Three bounded reads per page plus job-ID chunks; no per-Take SQL."""
    from shared import db
    ids = [row['id'] for row in conversations]
    owners = {row['id']: row['owner_id'] for row in conversations}
    marks = ','.join(['%s'] * len(ids))
    with db.tx() as cur:
        cur.execute("SELECT job_id,conversation_id,media_kind,item_id,task_id,state FROM provider_attempts "
                    "FORCE INDEX(ix_provider_conversation) WHERE conversation_id IN (" + marks + ") "
                    "AND is_deleted=0 LIMIT %s", (*ids, MAX_TAKES + 1))
        attempts = cur.fetchall()
        if len(attempts) > MAX_TAKES:
            raise ValueError('Provider evidence page exceeds migration bound')
        jobs = {}
        job_ids = sorted({row['job_id'] for row in attempts})
        for start in range(0, len(job_ids), 100):
            page = job_ids[start:start + 100]
            cur.execute("SELECT id,owner_id,conversation_id,run_id,generation_domain,kind FROM media_jobs "
                        "WHERE id IN (" + ','.join(['%s'] * len(page)) + ") AND is_deleted=0 LIMIT 100", page)
            jobs.update({row['id']: row for row in cur.fetchall()})
    grouped = {cid: [] for cid in ids}
    for row in attempts:
        job = jobs.get(row['job_id'])
        cid = row['conversation_id']
        if (not job or job['conversation_id'] != cid or job['owner_id'] != owners[cid]
                or job['kind'] != 'run_generation' or job['generation_domain'] != row['media_kind']):
            raise ValueError('Provider/job owner, conversation or media domain mismatch')
        grouped[cid].append({**row, 'owner_id': job['owner_id'],
                             'kind': row['media_kind'], 'run_id': job['run_id']})
    return grouped


def creative_evidence(conversations):
    """Batch original SQL creative documents; older V4 backfill kept them here."""
    from shared import db
    if not 1 <= len(conversations) <= 10:
        raise ValueError('Creative evidence requires one bounded conversation page')
    ids = [row['id'] for row in conversations]
    if len(set(ids)) != len(ids):
        raise ValueError('Creative evidence page contains duplicate conversations')
    maximum = len(ids) * MAX_TARGETS
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute(CREATIVE_EVIDENCE_SQL.format(marks=','.join(['%s']*len(ids))), (*ids, maximum+1))
        rows = cur.fetchall()
    if len(rows) > maximum or any(row['script_bytes'] > 49152 for row in rows):
        raise ValueError('Original creative evidence exceeds migration bound')
    grouped = {cid:{} for cid in ids}
    for row in rows:
        group = grouped[row['conversation_id']]
        if len(group) >= MAX_TARGETS:
            raise ValueError('Original creative evidence per conversation exceeds migration bound')
        group[row['run_id']] = row
    return grouped


def prepare_conversation(row, evidence, store, temporary, *, source_schema, source_ruleset,
                         creative_records=None):
    from shared import db, generation_scope, script_confirmation
    from shared.workspace import workspace_key
    raw_manifest = row['workspace']
    if isinstance(raw_manifest, (str, bytes)) and len(raw_manifest) > MAX_JSON_BYTES:
        raise ValueError('Workspace metadata exceeds migration byte bound')
    manifest = db.decode(raw_manifest) or {}
    if not isinstance(manifest, dict) or len(manifest) > MAX_FILES:
        raise ValueError('Workspace manifest exceeds migration bound')
    updated = deepcopy(manifest)
    plans = []
    preserved_runs = []
    run_files = [name for name in manifest if name.startswith('runs/') and name.endswith('/run_state.json')]
    if len(run_files) > MAX_TARGETS:
        raise ValueError('Historical run count exceeds migration bound')
    byte_count = 0
    for index, name in enumerate(sorted(run_files)):
        workspace_key(name)
        if len(Path(name).parts) != 3:
            raise ValueError('Unexpected historical run path')
        ref = manifest[name]
        size = ref.get('size')
        if type(size) is not int or not 0 <= size <= MAX_JSON_BYTES:
            raise ValueError('Run object exceeds migration byte bound')
        byte_count += size
        if byte_count > MAX_JSON_BYTES * 2:
            raise ValueError('Conversation run bytes exceed migration bound')
        path = temporary / (str(index) + '.json')
        store.get(ref, path)
        state = read_json(path)
        if state.get('run_id') != Path(name).parts[1]:
            raise ValueError('Run object identity does not match workspace path')
        if (state.get('schema_version') == 'video_agent.run_state/v1'
                and state.get('shooting_ruleset') is None and state.get('plan_version') is None):
            # This exact pre-V3 archive was already non-executable in V5 and
            # explicitly preserved by backfill_v4_scripts. Keep its original
            # bytes, Take identities and workspace; never fabricate a current
            # executable plan, projection or consent from historical records.
            preserved_runs.append(name)
            continue
        current = (state.get('schema_version'), state.get('shooting_ruleset'))
        target = (orchestrator.RUN_STATE_SCHEMA, orchestrator.SHOOTING_RULESET)
        if current not in ((source_schema, source_ruleset), target):
            raise ValueError('Historical run protocol is not explicitly reviewed')
        converted = convert_run_state(state, [item for item in evidence if item['run_id'] == state['run_id']],
            conversation_id=row['id'], owner_id=row['owner_id'],
            source_schema=current[0], source_ruleset=current[1])
        source_creative = None
        if not converted.get('script_doc'):
            # V4 backfill stored the exact creative document only in SQL. Read
            # that reviewed authority; never generate new prose or confirmations.
            original = (creative_records or {}).get(state['run_id'])
            if original and (original.get('conversation_id') != row['id'] or original.get('run_id') != state['run_id']):
                raise ValueError('Original SQL creative owner/conversation/run mismatch')
            if not original or original['plan_version'] != state.get('plan_version'):
                raise ValueError('Missing exact original SQL creative document/version for historical run')
            document = db.decode(original['script_doc'])
            original_prepared = script_confirmation.prepare({
                'run_id':state['run_id'], 'plan_version':state['plan_version'], 'script_doc':document})
            if original_prepared['content_hash'] != original['content_hash']:
                raise ValueError('Original SQL creative document hash mismatch')
            converted['script_doc'] = deepcopy(document)
            source_creative = {'plan_version':original['plan_version'], 'content_hash':original['content_hash'],
                               'mtime':original['mtime'], 'script_sha256':original['script_sha256']}
        # Existing creative data must satisfy the final contract, without
        # inventing missing shot_spec or user consent.
        creative = script_confirmation.prepare(converted)
        if converted != state:
            path.write_text(json.dumps(converted, ensure_ascii=False, sort_keys=True))
            updated[name] = store.put(path)
        plans.append({'state': converted, 'creative': creative, 'protocol_changed': current != target,
                      'source_creative':source_creative})
    for plan in plans:
        plan['generation'] = generation_scope.prepare(plan.pop('state'), updated)
    return {'row': row, 'manifest': updated, 'plans': plans, 'preserved_runs': preserved_runs}


def commit_conversation(prepared):
    from shared import db, generation_scope, maintenance, script_confirmation, workspace_projection
    maintenance.require_offline()
    row = prepared['row']
    with db.tx() as cur:
        cur.execute('SELECT owner_id,workspace,checkpoint,mtime,is_deleted FROM conversations WHERE id=%s FOR UPDATE',
                    (row['id'],))
        actual = cur.fetchone()
        if (not actual or actual['is_deleted'] or any(actual[key] != row[key]
                for key in ('owner_id', 'workspace', 'checkpoint', 'mtime'))):
            raise RuntimeError('Conversation CAS changed during offline conversion')
        plans = prepared['plans']
        run_ids = [plan['generation']['run_id'] for plan in plans]
        marks = ','.join(['%s'] * len(run_ids))
        cur.execute('SELECT run_id,plan_version,targets,creative_hash FROM generation_plans '
                    'WHERE conversation_id=%s AND run_id IN ('+marks+') AND is_deleted=0 LIMIT 100', (row['id'],*run_ids))
        old_generation = {item['run_id']: item for item in cur.fetchall()}
        cur.execute('SELECT run_id,plan_version,content_hash,mtime,' + CREATIVE_DOC_DIGEST_SQL + ' FROM creative_plans '
                    'WHERE conversation_id=%s AND run_id IN ('+marks+') AND is_deleted=0 LIMIT 100', (row['id'],*run_ids))
        old_creative = {item['run_id']: item for item in cur.fetchall()}
        dirty = []
        for plan in plans:
            generation, creative = plan['generation'], plan['creative']
            old_g, old_c = old_generation.get(generation['run_id']), old_creative.get(generation['run_id'])
            original = plan.get('source_creative')
            if original and (not old_c or any(old_c[key] != original[key] for key in original)):
                raise RuntimeError('Original SQL creative authority changed during offline conversion')
            if (plan['protocol_changed'] or not old_g or not old_c
                    or old_g['plan_version'] != generation['plan_version']
                    or db.decode(old_g['targets']) != generation['targets']
                    or old_g['creative_hash'] != generation['creative_hash']
                    or old_c['plan_version'] != creative['plan_version']
                    or old_c['content_hash'] != creative['content_hash']):
                dirty.append(plan)
        manifest_changed = (db.decode(row['workspace']) or {}) != prepared['manifest']
        if not manifest_changed and not dirty:
            return False
        if manifest_changed:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND owner_id=%s AND mtime=%s AND is_deleted=0',
                        (db.encode(prepared['manifest']), row['id'], row['owner_id'], row['mtime']))
            if cur.rowcount != 1:
                raise RuntimeError('Conversation CAS rejected offline conversion')
            workspace_projection.replace(cur, row['id'], prepared['manifest'])
        for plan in dirty:
            script_confirmation.sync(cur, row['id'], plan['creative'])
            generation_scope.sync(cur, row['id'], plan['generation'], invalidate_all=plan['protocol_changed'])
            if plan['protocol_changed']:
                rid = plan['generation']['run_id']
                cur.execute('UPDATE creative_plans SET confirmed_hash=NULL,confirmation_gate_id=NULL '
                            'WHERE conversation_id=%s AND run_id=%s AND is_deleted=0', (row['id'], rid))
    return True


def validate_batch_options(batch_size, pause_ms):
    if type(batch_size) is not int or not 1 <= batch_size <= 10:
        raise ValueError('Migration batch_size must be between 1 and 10')
    if type(pause_ms) is not int or not 50 <= pause_ms <= 5000:
        raise ValueError('Migration pause_ms must be between 50 and 5000')


def apply_receipts(store, temporary, *, source_schema, source_ruleset, batch_size=10, pause_ms=100):
    """Stopped-system conversion with immutable objects and per-conversation CAS.

    Restart always scans from zero and revalidates every original paid identity.
    Completed page writes remain valid if a later page blocks; old objects and
    full snapshot remain available. Caller must snapshot before invoking apply.
    """
    from shared import db
    validate_batch_options(batch_size, pause_ms)
    assert_quiescent()
    after = changed = scanned = preserved = 0
    while True:
        with db.tx() as cur:
            cur.execute('SELECT pk_id,id,owner_id,mtime,OCTET_LENGTH(workspace) AS workspace_bytes,'
                        'OCTET_LENGTH(checkpoint) AS checkpoint_bytes,'
                        'CASE WHEN OCTET_LENGTH(workspace)<=%s THEN workspace ELSE NULL END AS workspace,'
                        'CASE WHEN OCTET_LENGTH(checkpoint)<=%s THEN checkpoint ELSE NULL END AS checkpoint '
                        'FROM conversations WHERE pk_id>%s AND is_deleted=0 ORDER BY pk_id LIMIT %s',
                        (MAX_JSON_BYTES, MAX_JSON_BYTES, after, batch_size))
            rows = cur.fetchall()
            if any((row['workspace_bytes'] or 0) > MAX_JSON_BYTES or (row['checkpoint_bytes'] or 0) > MAX_JSON_BYTES
                   for row in rows):
                raise ValueError('Conversation metadata exceeds migration byte bound')
        if not rows:
            return {'conversations_scanned': scanned, 'conversations_changed': changed,
                    'historical_non_executable_runs_preserved': preserved}
        evidence = receipt_evidence(rows)
        creative_records = creative_evidence(rows)
        for row in rows:
            with tempfile.TemporaryDirectory(dir=temporary) as folder:
                prepared = prepare_conversation(row, evidence[row['id']], store, Path(folder),
                    source_schema=source_schema, source_ruleset=source_ruleset,
                    creative_records=creative_records[row['id']])
            preserved += len(prepared['preserved_runs'])
            if prepared['plans']:
                if commit_conversation(prepared):
                    changed += 1
            scanned += 1
        after = rows[-1]['pk_id']
        # Every page read and per-conversation CAS transaction has closed.
        # The maintenance barrier stays held; no business connection/row lock
        # is held during the bounded pause before reading the next page.
        time.sleep(pause_ms / 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    blueprints = sub.add_parser('blueprints', help='Prepare copies only; no DB or object writes')
    blueprints.add_argument('--source', type=Path, required=True)
    blueprints.add_argument('--output', type=Path, required=True)
    run = sub.add_parser('run', help='Convert one stopped-system JSON export only')
    for name in ('state', 'attempts', 'output'):
        run.add_argument('--'+name, type=Path, required=True)
    for name in ('conversation-id', 'owner-id', 'source-ruleset', 'source-schema'):
        run.add_argument('--'+name, required=True)
    apply = sub.add_parser('apply-receipts', help='OFFLINE SQL/object writes; stopped services and full backup required')
    apply.add_argument('--backup-dir', type=Path, required=True)
    apply.add_argument('--source-schema', required=True)
    apply.add_argument('--source-ruleset', required=True)
    apply.add_argument('--batch-size', type=int, default=10)
    apply.add_argument('--pause-ms', type=int, default=100)
    args = parser.parse_args()
    if args.command == 'apply-receipts':
        validate_batch_options(args.batch_size, args.pause_ms)
        from shared import maintenance
        from shared.objects import ObjectStore
        from shared.settings import DATA
        with maintenance.offline():
            assert_quiescent()
            snapshot = maintenance.snapshot(args.backup_dir)
            with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder:
                report = apply_receipts(ObjectStore(), Path(folder), source_schema=args.source_schema,
                                        source_ruleset=args.source_ruleset, batch_size=args.batch_size,
                                        pause_ms=args.pause_ms)
            report['backup_sha256'] = snapshot['file_sha256']
            (args.backup_dir / 'v6-receipts-result.json').write_text(json.dumps(report) + '\n')
        print(json.dumps(report))
        return 0
    if args.command == 'blueprints':
        report = prepare_blueprints(args.source, args.output)
        print(json.dumps({'ready': report['ready'], 'packages': len(report['packages'])}))
        return 0 if report['ready'] else 1
    result = convert_run_state(read_json(args.state), read_json(args.attempts),
                               conversation_id=args.conversation_id, owner_id=args.owner_id,
                               source_ruleset=args.source_ruleset, source_schema=args.source_schema)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
