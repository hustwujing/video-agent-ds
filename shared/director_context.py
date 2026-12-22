"""Bounded committed director observations; never authorization or full history."""
from time import monotonic

from . import db, interactions
from .business import checked_id
from .workspace_projection import path_hash


def snapshot(conversation_id, lease, *, deadline, include_tasks=True):
    def check():
        if monotonic() >= deadline:
            raise TimeoutError('Director context refresh deadline exceeded')

    check()
    # Plan, confirmation and task observations must share one publication.
    # READ COMMITTED could pair an old active_run with a new file or task.
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        check()
        cur.execute('SELECT active_run FROM conversations WHERE id=%s AND lease=%s '
                    'AND lease_until>NOW(6) AND director_cancel_requested IS NULL AND is_deleted=0 LIMIT 1',
                    (conversation_id, lease))
        row = cur.fetchone()
        if row is None:
            raise db.LeaseLost()
        run_id = checked_id(row['active_run']) if row['active_run'] else None
        result = {'run_id':run_id, 'plan_ref':None}
        if run_id:
            name = f'runs/{run_id}/run_state.json'
            check()
            cur.execute('SELECT path,CASE WHEN OCTET_LENGTH(object_ref)<=16384 THEN object_ref END AS object_ref '
                        'FROM conversation_workspace_files '
                        'WHERE conversation_id=%s AND path_hash=%s AND is_deleted=0 LIMIT 1',
                        (conversation_id, path_hash(name)))
            file = cur.fetchone()
            if file:
                if file['path'] != name:
                    raise ValueError('Director context file identity mismatch')
                if file['object_ref'] is None:
                    raise ValueError('Director context reference exceeds byte bound')
                result['plan_ref'] = db.decode(file['object_ref'])
        if include_tasks:
            _tasks(cur, conversation_id, result, check)
        check()
    return result


def plan_reference(conversation_id, lease, *, deadline):
    result = snapshot(conversation_id, lease, deadline=deadline, include_tasks=False)
    return result['run_id'], result['plan_ref']


def select_writer(cur, cid, task_id):
    """Caller holds the fenced parent and has validated the exact task."""
    cur.execute('INSERT INTO director_context_state(conversation_id,writer_task_id) VALUES(%s,%s) '
        'ON DUPLICATE KEY UPDATE writer_task_id=VALUES(writer_task_id),mtime=NOW(6)',(cid,task_id))


def clear_writer(cur, cid):
    """Same transaction as successful plan_init; a rollback preserves focus."""
    cur.execute('UPDATE director_context_state SET writer_task_id=NULL WHERE conversation_id=%s AND is_deleted=0',(cid,))


def _tasks(cur, cid, result, check):
    from .research_selection import MAX_GROUPS

    def rows(sql, args, limit):
        check()
        cur.execute(sql + ' LIMIT %s', (*args, limit+1))
        found = cur.fetchall()
        if len(found) > limit:
            raise ValueError('Director context projection exceeds protocol bound')
        return found

    check()
    cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s AND is_deleted=0 LIMIT 1',(cid,))
    focus=cur.fetchone()
    writer=None
    if focus and focus['writer_task_id']:
        check()
        cur.execute('SELECT task_id,status,revision,artifact_version,session_ref IS NOT NULL AS has_session,'
            'CASE WHEN OCTET_LENGTH(session_ref)<=16384 THEN session_ref END AS ref,'
            '(artifact_version>0 AND confirmed_artifact_version=artifact_version '
            'AND confirmed_hash=content_hash AND confirmation_gate_id IS NOT NULL) AS confirmed '
            'FROM scriptwriter_tasks WHERE task_id=%s AND conversation_id=%s AND is_deleted=0 LIMIT 1',
            (focus['writer_task_id'],cid))
        writer = cur.fetchone()
        if not writer or (writer['has_session'] and writer['ref'] is None):
            raise ValueError('Director writer reference missing or oversized')
        writer['ref'] = db.decode(writer['ref'])
    result['writer'] = writer
    # Hard protocol limits preserve accepted tasks when admission is lowered.
    result['analyses'] = rows('SELECT task_id,revision,current_job_id,artifact_revision,'
        "LEFT(JSON_UNQUOTE(JSON_EXTRACT(source,'$.ref_id')),101) AS ref_id "
        'FROM video_analysis_tasks WHERE conversation_id=%s AND is_deleted=0 ORDER BY id DESC', (cid,), 64)
    active = rows("SELECT id,kind,status,phase,run_id,generation_domain,"
        "LEFT(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.phase')),20) AS business_phase,"
        "cancel_requested IS NOT NULL AS cancelling FROM media_jobs "
        "FORCE INDEX(ix_media_conversation_active) WHERE conversation_id=%s AND is_deleted=0 "
        "AND status IN ('queued','running') ORDER BY status,created_at,id",
        (cid,), 2)
    result['active_jobs'] = active
    jobs = {item['id']:item for item in active}
    result['groups'] = rows('SELECT group_id,modality,purpose,discovery_job_id FROM research_selection_groups '
        "WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id", (cid,), MAX_GROUPS)
    subjects = {group['discovery_job_id'] for group in result['groups'][:6]}
    missing = {item['current_job_id'] for item in result['analyses'] if item['current_job_id']} - jobs.keys()
    requested = tuple(sorted(missing | subjects))
    labels = {}
    if requested:
        check()
        cur.execute('SELECT id,kind,status,phase,cancel_requested IS NOT NULL AS cancelling,'
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.subject')),80) AS subject,"
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(result,'$.a2a_state')),20) AS a2a_state,"
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(result,'$.error.side_effect_state')),16) AS side_effect_state "
            'FROM media_jobs FORCE INDEX(uk_media_id) WHERE conversation_id=%s AND id IN %s AND is_deleted=0 LIMIT %s',
            (cid,requested,len(requested)))
        for item in cur.fetchall():
            labels[item['id']] = item.pop('subject')
            if item['id'] in missing:
                jobs[item['id']] = item
    for group in result['groups']:
        group['subject'] = labels.get(group.pop('discovery_job_id')) or ''
    result['jobs'] = jobs
    result['gates'] = rows('SELECT gate_id,revision,state,expires_at<=NOW(6) AS expired,'
        "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.gate_type')),32) AS gate_type,"
        "LEFT(JSON_UNQUOTE(JSON_EXTRACT(content,'$.media_modality')),16) AS modality "
        "FROM interaction_gates FORCE INDEX(idx_interaction_active) WHERE conversation_id=%s "
        "AND state IN ('pending','refreshing') AND is_deleted=0 ORDER BY state,id", (cid,), interactions.MAX_ACTIVE)
    result['pending_analysis'] = []
    result['approvals'] = []
    result['design_reviews'] = []
    if result.get('run_id'):
        from .director_permissions import snapshot as approval_snapshot
        check()
        result['approvals']=approval_snapshot(cur,cid,result['run_id'])
        from .design_reviews import pending as pending_design
        check()
        result['design_reviews']=pending_design(cur,cid,result['run_id'])
    from .catalog_selection import pending as pending_catalog
    check()
    result['pending_catalog'] = pending_catalog(cur,cid)
    if not result.get('run_id'):
        from .reference_dispatch import pending
        check()
        result['pending_analysis'] = pending(cur,cid)
