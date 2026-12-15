"""Offline additive creative metadata conversion; original workspaces stay intact."""
import json
import re
import sys
import tempfile
from pathlib import Path

from shared import db, maintenance, script_confirmation, generation_scope
from shared.objects import ObjectStore
from shared.runtime_config import value
from shared.settings import BUSINESS, DATA


MAX_STATE_BYTES = 16 * 1024 * 1024
MAX_WORKSPACE_BYTES = 16 * 1024 * 1024


def prepare_file(store, ref, run_id, destination, manifest):
    if type(ref.get('size')) is not int or not 0 < ref['size'] <= MAX_STATE_BYTES:
        raise ValueError('Historical plan metadata exceeds the migration byte bound')
    store.get(ref, destination)
    if destination.stat().st_size > MAX_STATE_BYTES:
        raise ValueError('Historical plan metadata exceeds the migration byte bound')
    state = json.loads(destination.read_text(encoding='utf-8'))
    if not isinstance(state, dict) or state.get('run_id') != run_id:
        raise ValueError('Historical plan identity differs from workspace identity')
    if (state.get('schema_version') == 'video_agent.run_state/v1'
            and state.get('shooting_ruleset') is None and state.get('plan_version') is None):
        # This pre-V3 format was already non-executable in V3. Preserve its
        # original workspace and outputs, without fabricating a current plan
        # version or creative consent. Unknown formats still stop migration.
        return None
    if str(BUSINESS) not in sys.path:
        sys.path.insert(0, str(BUSINESS))
    from core.orchestrator import build_default_script_doc
    # Historical V4-only tool: never reinterpret the current V6 runtime marker.
    historical_ruleset = "ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3"
    if state.get('schema_version') != 'video_agent.run_state/v2' or state.get('shooting_ruleset') != historical_ruleset:
        raise ValueError('Historical plan uses an unsupported shooting protocol; preserve it and stop migration')
    if len(state.get('video_shots', [])) > 100 or len(state.get('bound_characters', [])) > 24:
        raise ValueError('Historical plan exceeds V4 confirmation bounds; preserve it and stop migration')
    # No source confirmation flags become authority. Existing immutable plan,
    # takes, task IDs, references and timestamps are never rewritten here.
    state['script_doc'] = state.get('script_doc') or build_default_script_doc(state)
    return script_confirmation.prepare(state), generation_scope.prepare(state, manifest)


def backfill(*, store=None):
    maintenance.require_offline()
    store = store or ObjectStore()
    after = 0
    counts = {'conversations': 0, 'plans': 0, 'inserted': 0, 'existing': 0, 'legacy_preserved': 0,
              'confirmation_hash_converted':0, 'generation_plans':0}
    (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='v4-script-migration-', dir=DATA / 'tmp') as folder:
        destination = Path(folder) / 'run_state.json'
        while True:
            maintenance.check_authority()
            with db.tx() as cur:
                cur.execute('SELECT pk_id,id,is_deleted,OCTET_LENGTH(workspace) AS workspace_bytes,'
                            'CASE WHEN OCTET_LENGTH(workspace)<=%s THEN workspace ELSE NULL END AS workspace '
                            'FROM conversations WHERE pk_id>%s ORDER BY pk_id LIMIT 1', (MAX_WORKSPACE_BYTES, after))
                row = cur.fetchone()
            if not row:
                break
            if row['workspace_bytes'] and row['workspace_bytes'] > MAX_WORKSPACE_BYTES:
                raise ValueError('Historical workspace exceeds the migration byte bound')
            manifest = db.decode(row['workspace']) or {}
            if not isinstance(manifest, dict) or len(manifest) > value('CONVERSATION_WORKSPACE_MAX_FILES'):
                raise ValueError('Historical workspace exceeds the file bound')
            for name, ref in manifest.items():
                if not re.fullmatch(r'runs/[\w.-]{1,100}/run_state\.json', name):
                    continue
                run_id = name.split('/')[1]
                pair = prepare_file(store, ref, run_id, destination, manifest)
                maintenance.check_authority()
                if pair is None:
                    counts['legacy_preserved'] += 1
                    continue
                prepared,generation=pair
                with db.tx() as cur:
                    cur.execute('SELECT workspace,is_deleted FROM conversations WHERE id=%s FOR UPDATE', (row['id'],))
                    current = cur.fetchone()
                    if not current or db.decode(current['workspace']) != manifest or current['is_deleted'] != row['is_deleted']:
                        raise RuntimeError('Historical workspace changed during offline conversion')
                    cur.execute('SELECT plan_version,content_hash,script_doc,confirmed_hash FROM creative_plans '
                                'WHERE conversation_id=%s AND run_id=%s LIMIT 1 FOR UPDATE', (row['id'], run_id))
                    old = cur.fetchone()
                    if old:
                        legacy_hash=db.fingerprint([run_id,prepared['plan_version'],prepared['script_doc']])
                        if (old['content_hash'] not in {prepared['content_hash'],legacy_hash} or old['plan_version'] != prepared['plan_version'] or
                                db.decode(old['script_doc']) != prepared['script_doc']):
                            raise RuntimeError('Existing creative authority differs from immutable historical plan')
                        if old['content_hash'] != prepared['content_hash']:
                            # Convert consent only when the original exact content
                            # was confirmed. Never infer consent from source JSON.
                            confirmed=prepared['content_hash'] if old['confirmed_hash']==legacy_hash else None
                            cur.execute('UPDATE creative_plans SET content_hash=%s,confirmed_hash=%s,mtime=mtime '
                                        'WHERE conversation_id=%s AND run_id=%s AND content_hash=%s',
                                        (prepared['content_hash'],confirmed,row['id'],run_id,legacy_hash))
                            counts['confirmation_hash_converted']+=1
                        counts['existing'] += 1
                    else:
                        cur.execute('INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc,is_deleted) '
                                    'VALUES(%s,%s,%s,%s,%s,%s)', (row['id'], run_id, prepared['plan_version'],
                                    prepared['content_hash'], db.encode(prepared['script_doc']), row['is_deleted']))
                        counts['inserted'] += 1
                    cur.execute('INSERT INTO generation_plans(conversation_id,run_id,plan_version,targets,creative_hash,is_deleted) '
                                'VALUES(%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE plan_version=VALUES(plan_version),'
                                'targets=VALUES(targets),creative_hash=VALUES(creative_hash),is_deleted=VALUES(is_deleted)',
                                (row['id'],run_id,generation['plan_version'],db.encode(generation['targets']),
                                 generation['creative_hash'],row['is_deleted']))
                    counts['generation_plans']+=1
                counts['plans'] += 1
            counts['conversations'] += 1
            after = row['pk_id']
    return counts
