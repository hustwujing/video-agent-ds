"""Creative consent is bound to a plan version, independent of paid approval."""
from . import db
from .business import checked_id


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
    return {'run_id': run_id, 'plan_version': version, 'content_hash': fingerprint, 'script_doc': clean}


def sync(cur, cid, prepared):
    """Same transaction as plan/workspace CAS; caller owns conversation lock."""
    cur.execute('SELECT content_hash,confirmed_hash FROM creative_plans WHERE conversation_id=%s AND run_id=%s AND is_deleted=0 FOR UPDATE',
                (cid, prepared['run_id']))
    old = cur.fetchone()
    if old and old['content_hash'] == prepared['content_hash']:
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
