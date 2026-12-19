"""Offline conversion of original storyboard object references, without model calls.

Original request identities and receipts remain unchanged; settings retain every
replaced object reference. Failed conversion leaves writers stopped and can rerun.
"""
import json
from pathlib import Path
import tempfile
from time import monotonic

from shared import agent_policy, db, maintenance, storyboard_storage
from shared.objects import ObjectStore
from shared.runtime_config import OPTIONS, value
from shared.settings import DATA
from shared.storage_budget import require_space


class Converter:
    def __init__(self, store=None, temporary_root=None):
        self.store = store or ObjectStore.attachments()
        self.root = Path(temporary_root or DATA)
        self.maximum = OPTIONS['STORYBOARD_SESSION_BYTES'][2]

    def get(self, ref):
        if not isinstance(ref, dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= self.maximum:
            raise ValueError('Original storyboard object exceeds the migration bound')
        require_space(self.root, 3 * self.maximum)
        with tempfile.TemporaryDirectory(prefix='storyboard-convert-', dir=self.root) as directory:
            path = Path(directory) / 'object.json'
            storyboard_storage.run(self.store, 'get', path, ref=ref, check=maintenance.check_authority,
                deadline=monotonic() + value('STORYBOARD_STORAGE_SECONDS'))
            result = json.loads(path.read_bytes())
        if not isinstance(result, dict):
            raise ValueError('Original storyboard object is not a JSON object')
        return result

    def put(self, data):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if len(body) > self.maximum:
            raise ValueError('Converted storyboard object exceeds the migration bound')
        require_space(self.root, 3 * self.maximum)
        with tempfile.TemporaryDirectory(prefix='storyboard-convert-', dir=self.root) as directory:
            path = Path(directory) / 'object.json'
            path.write_bytes(body)
            return storyboard_storage.run(self.store, 'put', path, check=maintenance.check_authority,
                deadline=monotonic() + value('STORYBOARD_STORAGE_SECONDS'))

    def task(self, task, operations):
        """At most 16 operations; only one object body is resident at a time."""
        maintenance.require_offline()
        if len(operations) > OPTIONS['STORYBOARD_REQUEST_LIMIT'][2]:
            raise ValueError('Original storyboard operation count exceeds the hard bound')
        original = db.decode(task['session_ref'])
        candidate = original or next((db.decode(op['input_ref']) for op in operations if op['input_ref']), None)
        if candidate is None:
            if task['status'] != 'failed' or operations:
                raise ValueError('Original storyboard has no recoverable settings evidence')
            # No paid step or editable context exists. Do not invent a model.
            return False
        body = self.get(candidate)
        session = body if original else body['session']
        model = agent_policy.model_name(session['model'])
        del session, body
        sources = {'session_ref': original, 'operations': [
            {key: db.decode(op[key]) if key.endswith('_ref') else op[key]
             for key in ('id', 'task_id', 'revision', 'input_ref', 'result_ref')}
            for op in operations]}
        settings = {'role': 'storyboard', 'model': model, 'policy_revision': 0,
            'selection_revision': 0, 'profile': None, 'profile_name': 'original-stored-prompt',
            'prompt_ref': None, 'migration_sources': sources}
        settings['settings_hash'] = db.fingerprint(settings)
        converted = {}

        def convert(ref, is_input):
            if not ref:return None
            ref = db.decode(ref)
            key = (db.fingerprint(ref), is_input)
            if key in converted:return converted[key]
            payload = self.get(ref)
            session = payload['session'] if is_input else payload
            if session.get('model') != model or session.get('task_id') not in (None, task['task_id']):
                raise ValueError('Original storyboard model/task identity is inconsistent')
            if session.get('settings_hash') and session['settings_hash'] != settings['settings_hash']:
                raise ValueError('Unrecognized original storyboard settings snapshot')
            session['settings_hash'] = settings['settings_hash']
            converted[key] = self.put(payload)
            return converted[key]

        next_session = convert(original, False)
        updates = [(db.encode(convert(op['input_ref'], True)) if op['input_ref'] else None,
                    db.encode(convert(op['result_ref'], False)) if op['result_ref'] else None,
                    op['id'], op['task_id'], op['revision']) for op in operations]
        maintenance.require_offline()
        with db.tx() as cur:
            cur.execute('SELECT effective_settings,revision,session_ref FROM storyboard_tasks WHERE id=%s FOR UPDATE', (task['id'],))
            current = cur.fetchone()
            if (not current or current['effective_settings'] is not None or current['revision'] != task['revision']
                    or db.decode(current['session_ref']) != original):
                raise ValueError('Original storyboard changed during offline conversion')
            if updates:
                cur.executemany('UPDATE storyboard_operations SET input_ref=%s,result_ref=%s,mtime=mtime '
                    'WHERE id=%s AND task_id=%s AND revision=%s', updates)
                if cur.rowcount != len(updates):
                    raise ValueError('Original storyboard operation identity changed during conversion')
            cur.execute('UPDATE storyboard_tasks SET effective_settings=%s,session_ref=%s,mtime=mtime WHERE id=%s',
                (db.encode(settings), db.encode(next_session) if next_session else None, task['id']))
        return True

    def run(self):
        maintenance.require_offline()
        after = converted = no_evidence = 0
        while True:
            with db.tx() as cur:
                cur.execute('SELECT id,task_id,status,revision,session_ref,effective_settings FROM storyboard_tasks '
                            'FORCE INDEX(PRIMARY) WHERE id>%s ORDER BY id LIMIT 32', (after,))
                tasks = cur.fetchall()
                if not tasks:break
                pending = [task for task in tasks if task['effective_settings'] is None]
                operations = []
                if pending:
                    cur.execute('SELECT id,task_id,revision,input_ref,result_ref FROM storyboard_operations '
                        'WHERE task_id IN (' + ','.join(['%s'] * len(pending)) + ') ORDER BY task_id,revision LIMIT %s',
                        [*(task['task_id'] for task in pending), len(pending) * OPTIONS['STORYBOARD_REQUEST_LIMIT'][2] + 1])
                    operations = cur.fetchall()
                    if len(operations) > len(pending) * OPTIONS['STORYBOARD_REQUEST_LIMIT'][2]:
                        raise ValueError('Original storyboard operations exceed the page bound')
            by_task = {task['task_id']: [] for task in pending}
            for operation in operations:by_task[operation['task_id']].append(operation)
            for task in pending:
                if self.task(task, by_task[task['task_id']]):converted += 1
                else:no_evidence += 1
            after = tasks[-1]['id']
        return {'converted': converted, 'without_request_evidence': no_evidence}


def preserved_columns(fingerprints):
    """Only the explicitly converted references/settings may change.

    Converter retains their exact source identities in migration_sources. All
    original request, response, status, budget, ownership and time columns are
    included in the independent before/after business fingerprint.
    """
    converted = {'storyboard_tasks': {'session_ref', 'effective_settings'},
                 'storyboard_operations': {'input_ref', 'result_ref'}}
    return {table: [column for column in row['columns'] if column not in converted.get(table, ())]
            for table, row in fingerprints.items()}
