"""Creative consent is bound to a plan version, independent of paid approval."""
import hashlib
import json
from . import db
from .business import checked_id


def writer_card(task, session):
    """Outside SQL: validate the exact full artifact before freezing a visible card."""
    artifact = session.get('artifact')
    if not isinstance(artifact, dict):
        raise ValueError('编剧稿件尚未完成')
    digest = hashlib.sha256(json.dumps(artifact, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    if (task['status'] != 'completed' or session.get('status') != 'completed'
            or session.get('task_id') != task['task_id'] or session.get('revision') != task['revision']
            or session.get('artifact_version') != task['artifact_version']
            or digest != task['content_hash'] or digest != session.get('content_sha256')):
        raise ValueError('编剧稿件与当前准确版本不一致，请重新读取')
    return {'script_doc': artifact['script_doc'], 'script_artifact': artifact,
            'script_hash': digest, 'script_revision': task['revision'],
            'script_task_id': task['task_id'], 'script_version': task['artifact_version']}


def current_writer(cur, cid, content):
    """Caller holds the conversation lock; never reads object storage in SQL."""
    cur.execute('SELECT task_id,status,revision,artifact_version,content_hash FROM scriptwriter_tasks '
        'WHERE task_id=%s AND conversation_id=%s AND is_deleted=0 FOR UPDATE',
        (checked_id(content.get('script_task_id')), cid))
    current = cur.fetchone()
    if (not current or current['status'] != 'completed'
            or current['revision'] != content.get('script_revision')
            or current['artifact_version'] != content.get('script_version')
            or current['content_hash'] != content.get('script_hash')):
        raise ValueError('编剧稿件已变化，请读取并确认最新版本')
    return current


def record_writer_confirmation(cur, cid, content, gate_id):
    current = current_writer(cur, cid, content)
    cur.execute('UPDATE scriptwriter_tasks SET confirmed_artifact_version=artifact_version,'
        'confirmed_hash=content_hash,confirmation_gate_id=%s WHERE task_id=%s AND revision=%s AND is_deleted=0',
        (gate_id, current['task_id'], current['revision']))
    from .director_context import select_writer
    select_writer(cur,cid,current['task_id'])
    db.event(cur, cid, 'script.confirmed', {'script_task_id': current['task_id'],
        'script_version': current['artifact_version'], 'script_hash': current['content_hash'], 'gate_id': gate_id})


def validate_writer_edits(content, edits):
    from .script_edits import validate
    if content.get('script_pages'):
        from .script_pages import line_keys
        known = line_keys(content)
        validate(edits, known_line=lambda key: hashlib.sha256(key.encode()).digest() in known)
    else:
        validate(edits, artifact=content['script_artifact'])


def handoff_snapshot(cid, task, session):
    card = writer_card(task, session)
    if session['context_bundle'].get('production_mode') != 'video':
        raise ValueError('纯剧本请先转为拍摄稿，补齐总时长与画幅')
    return {'conversation_id': cid, 'script_task_id': task['task_id'],
            'script_version': task['artifact_version'], 'script_revision': task['revision'],
            'content_sha256': card['script_hash'], 'artifact': card['script_artifact'],
            'production': session['context_bundle']}


def validate_handoff(cur, cid, snapshot, *, require_confirmation=False):
    """Fence the original source after object I/O; caller holds the parent row."""
    if snapshot.get('conversation_id') != cid:
        raise ValueError('编剧交接不属于当前会话')
    current = current_writer(cur, cid, {**snapshot, 'script_hash': snapshot.get('content_sha256')})
    frozen = snapshot['production'].get('_material_refs')
    if frozen is None:
        raise ValueError('原编剧稿件缺少准确素材版本快照')
    actual = material_snapshot(cur, cid)
    if not {(row['item_id'], row['item_version']) for row in frozen} <= {
            (row['item_id'], row['item_version']) for row in actual}:
        raise ValueError('编剧依赖素材版本已变化，请重新核对原稿')
    if require_confirmation:
        cur.execute('SELECT confirmed_artifact_version,confirmed_hash,confirmation_gate_id '
                    'FROM scriptwriter_tasks WHERE task_id=%s AND is_deleted=0', (current['task_id'],))
        consent = cur.fetchone()
        if (consent['confirmed_artifact_version'] != current['artifact_version']
                or consent['confirmed_hash'] != current['content_hash'] or not consent['confirmation_gate_id']):
            return None
        return consent['confirmation_gate_id']
    return current


def material_snapshot(cur, cid):
    from .runtime_config import value
    limit = value('CONVERSATION_MATERIAL_REF_LIMIT')
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs '
                'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s', (cid, limit + 1))
    rows = cur.fetchall()
    if len(rows) > limit:
        raise ValueError('会话素材版本数量超过交接上限')
    return rows


def inherit(cur, cid, prepared, snapshot, *, equivalent):
    """Only a freshly proved plan and the original SQL confirmation can inherit."""
    from .runtime_config import value
    gate = validate_handoff(cur, cid, snapshot, require_confirmation=True)
    if not equivalent or not value('SCRIPT_CONFIRM_INHERIT_ENABLED') or not gate:
        return False
    cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash,confirmation_gate_id=%s '
                'WHERE conversation_id=%s AND run_id=%s AND content_hash=%s AND is_deleted=0',
                (gate, cid, prepared['run_id'], prepared['content_hash']))
    if cur.rowcount != 1:
        raise ValueError('当前方案与交接校验版本不一致')
    db.event(cur, cid, 'script.confirmed', {'run_id': prepared['run_id'],
        'plan_version': prepared['content_hash'], 'gate_id': gate, 'inherited': True,
        'script_task_id': snapshot['script_task_id'], 'script_version': snapshot['script_version']})
    return True


def prepare(state):
    """Run outside transactions, after the compiler creates the actual script."""
    run_id = checked_id(state.get('run_id'))
    version = state.get('plan_version')
    doc = state.get('script_doc')
    if type(version) is not int or version < 1 or not isinstance(doc, dict) or not doc:
        raise ValueError('方案尚未生成可确认的剧本')
    # Preview URLs and local filenames aren't creative content or consent.
    clean = dict(doc)
    clean['cast_list'] = [{key: value for key, value in row.items() if key in {'name','role','ref_token'}}
                          for row in doc.get('cast_list', [])]
    if len(db.encode(clean).encode()) > 49152 or len(clean.get('shots_outline', [])) > 100 or len(clean['cast_list']) > 24:
        raise ValueError('剧本内容超过确认卡片上限')
    fingerprint = db.fingerprint([run_id, clean])
    return {'run_id': run_id, 'plan_version': version, 'content_hash': fingerprint, 'script_doc': clean,
            'source_lineage': state.get('script_lineage')}


def sync(cur, cid, prepared):
    """Same transaction as plan/workspace CAS; caller owns conversation lock."""
    cur.execute('SELECT content_hash,confirmed_hash,plan_version FROM creative_plans WHERE conversation_id=%s AND run_id=%s AND is_deleted=0 FOR UPDATE',
                (cid, prepared['run_id']))
    old = cur.fetchone()
    # A changed compiled plan must prove inherited consent again, even when its
    # short display document happens to be identical. Paid approvals are separate.
    changed_source_plan = bool(prepared.get('source_lineage') and old
                               and old['plan_version'] != prepared['plan_version'])
    if old and old['content_hash'] == prepared['content_hash'] and not changed_source_plan:
        cur.execute('UPDATE creative_plans SET plan_version=%s WHERE conversation_id=%s AND run_id=%s AND is_deleted=0',
                    (prepared['plan_version'],cid,prepared['run_id']))
        return
    cur.execute('INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc) VALUES(%s,%s,%s,%s,%s) '
                'ON DUPLICATE KEY UPDATE plan_version=VALUES(plan_version),content_hash=VALUES(content_hash),script_doc=VALUES(script_doc),'
                'confirmed_hash=NULL,confirmation_gate_id=NULL,is_deleted=0',
                (cid, prepared['run_id'], prepared['plan_version'], prepared['content_hash'], db.encode(prepared['script_doc'])))
    if old and old['confirmed_hash']:
        db.event(cur, cid, 'script.invalidated', {'run_id': prepared['run_id'], 'plan_version': prepared['content_hash']})


def read(cur, cid, run_id):
    cur.execute('SELECT run_id,plan_version,content_hash,script_doc,confirmed_hash FROM creative_plans '
                'WHERE conversation_id=%s AND run_id=%s AND is_deleted=0 LIMIT 1', (cid, checked_id(run_id)))
    row = cur.fetchone()
    if not row:
        raise ValueError('当前方案尚未建立剧本确认版本')
    return {'run_id': row['run_id'], 'plan_version': row['content_hash'], 'version_number': row['plan_version'],
            'script_doc': db.decode(row['script_doc']), 'script_confirmed': row['confirmed_hash'] == row['content_hash']}


def record_confirmation(cur, cid, content, conversation, gate_id):
    run_id = content.get('run_id')
    manifest = db.decode(conversation['workspace']) or {}
    if 'runs/' + checked_id(run_id) + '/run_state.json' not in manifest:
        raise ValueError('方案已变化，无法确认旧剧本')
    current = read(cur, cid, run_id)
    if current['plan_version'] != content.get('plan_version'):
        raise ValueError('剧本版本已变化，请确认最新剧本')
    cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash,confirmation_gate_id=%s '
                'WHERE conversation_id=%s AND run_id=%s AND content_hash=%s AND is_deleted=0',
                (gate_id, cid, run_id, current['plan_version']))
    db.event(cur, cid, 'script.confirmed', {'run_id': run_id, 'plan_version': current['plan_version'], 'gate_id': gate_id})


def require_confirmed(cur, cid, run_id):
    current = read(cur, cid, run_id)
    if not current['script_confirmed']:
        raise ValueError('请先让用户确认当前版本剧本，再请求付费或合片授权')
    return current


def decorate(cur, cid, model):
    """Project SQL consent only onto the same immutable plan version."""
    current = read(cur, cid, model.get('run_id'))
    if model.get('plan_version') != current['version_number']:
        raise ValueError('方案已更新，请重新读取最新剧本')
    model={key:value for key,value in model.items() if key not in {'generation_auth','script_confirmed_version'}}
    return {**model, 'script_doc': current['script_doc'], 'script_confirmed': current['script_confirmed'],
            'script_confirmation_version': current['plan_version']}
