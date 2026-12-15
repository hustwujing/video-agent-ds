"""Close only an exact owned video canary; never drive the global delete queue."""
import time

from v6_video_acceptance import require


TERMINAL = {'completed', 'failed', 'cancelled'}


def begin_cleanup(report):
    from shared import conversation_deletion, db, materials, turns
    case = report['fixture']
    require(report.get('business_passed') is True and report.get('jobs')
            and all(row.get('verified') and row.get('job_id') for row in report['jobs']),
            'Only positively verified original jobs may enter cleanup')
    expected = {row['job_id'] for row in report['jobs']}
    if report.get('reused_parent'):
        expected.add(report['reused_parent']['job_id'])
    username = 'real-material-' + case['uid'][:12]
    with db.tx() as cur:
        cur.execute('SELECT owner_id,is_deleted,deletion_state,lease,director_turn_id,director_cancel_requested FROM conversations WHERE id=%s FOR UPDATE', (case['cid'],))
        row = cur.fetchone()
        require(row and row['owner_id'] == case['uid'], 'Original cleanup owner differs')
        cur.execute('SELECT username FROM accounts WHERE id=%s', (case['uid'],))
        account = cur.fetchone()
        require(account and account['username'] == username, 'Cleanup is restricted to original artificial account')
        cur.execute('SELECT id FROM conversations WHERE owner_id=%s ORDER BY is_deleted,created_at,id LIMIT 2', (case['uid'],))
        require([item['id'] for item in cur.fetchall()] == [case['cid']], 'Test account owns another conversation')
        if row['is_deleted']:
            require(row['deletion_state'] in {'deleting', 'deleted'}, 'Unknown original deletion state')
            return {'conversation_id': case['cid'], 'already_enqueued': True}
        require(not row['director_cancel_requested'], 'Original director cancellation must retain its own terminal semantics')
        require(row['lease'] == case['lease'] and row['director_turn_id'] == case['tid'], 'Original artificial director was replaced')
        cur.execute('SELECT id,status,phase,owner_id,run_id,kind,turn_id FROM media_jobs FORCE INDEX(uk_media_dedupe) WHERE conversation_id=%s ORDER BY dedupe_key LIMIT 5', (case['cid'],))
        jobs = cur.fetchall()
        require(0 < len(jobs) <= 3 and {job['id'] for job in jobs} == expected
                and all(job['status'] == 'completed' and job['phase'] != 'cleanup'
                        and job['owner_id'] == case['uid'] and job['run_id'] == report['run_id']
                        and job['kind'] == 'run_generation' and job['turn_id'] == case['tid'] for job in jobs),
                'Exact original media jobs are not closed')
        cur.execute("(SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_conversation_state) WHERE conversation_id=%s AND state='submitting' LIMIT 1) UNION ALL "
                    "(SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_conversation_state) WHERE conversation_id=%s AND state='accepted' LIMIT 1) UNION ALL "
                    "(SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_conversation_state) WHERE conversation_id=%s AND state='unknown' LIMIT 1) UNION ALL "
                    "(SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_conversation_state) WHERE conversation_id=%s AND state='collecting' LIMIT 1)", (case['cid'],) * 4)
        require(cur.fetchone() is None, 'Original provider work remains unresolved')
        marks = ','.join(['%s'] * len(jobs))
        cur.execute("SELECT id FROM sandbox_allocation_attempts FORCE INDEX(uk_allocation_attempt) WHERE job_id IN (" + marks + ") ORDER BY job_id,attempt_no LIMIT 1",
                    tuple(job['id'] for job in jobs))
        require(cur.fetchone() is None, 'Video-only fixture unexpectedly owns a sandbox allocation')
        cur.execute('SELECT id,source,status,owner_id,payload,dedupe_key,origin_turn_id,native_message_id,cancel_requested FROM turns FORCE INDEX(ix_turn_conversation) WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 9', (case['cid'],))
        rows = cur.fetchall()
        require(len(rows) <= 8, 'Owned callback bound exceeded')
        original = next((turn for turn in rows if turn['id'] == case['tid']), None)
        require(original and original['owner_id'] == case['uid'] and original['source'] == 'user'
                and original['status'] in {'running', 'completed'} and not original['cancel_requested'], 'Original artificial turn differs')
        pending = [turn for turn in rows if turn['id'] != case['tid'] and turn['status'] not in TERMINAL]
        for turn in pending:
            payload = db.decode(turn['payload']) or {}
            require(turn['source'] == 'media' and turn['status'] == 'queued' and turn['owner_id'] == case['uid']
                    and not turn['native_message_id'] and turn['origin_turn_id'] == case['tid']
                    and payload.get('job_id') in expected and turn['dedupe_key'] == 'media:' + payload.get('job_id', '')
                    and payload.get('origin_turn_id') == case['tid'] and payload.get('status') == 'completed'
                    and payload.get('kind') == 'run_generation' and payload.get('run_id') == report['run_id'],
                    'Callback is not an unconsumed continuation of this exact completed fixture job')
        cur.execute("UPDATE turns SET status='completed' WHERE id=%s AND conversation_id=%s AND status='running'", (case['tid'], case['cid']))
        materials.release(cur, 'turn', case['tid'])
        for turn in pending:
            require(turns.cancel(cur, case['cid'], turn['id']) == 'cancelled', 'Original media callback did not close')
        db.event(cur, case['cid'], 'test.fixture_cleanup', {'reason': 'exact_original_video_canary',
                 'cancelled_callback_count': len(pending)}, case['tid'])
        cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting',lease=NULL,lease_until=NULL,director_turn_id=NULL "
                    'WHERE id=%s AND owner_id=%s AND lease=%s AND is_deleted=0', (case['cid'], case['uid'], case['lease']))
        require(cur.rowcount == 1, 'Cleanup lost exact original lease')
        conversation_deletion.enqueue(cur, case['cid'])
    return {'conversation_id': case['cid'], 'already_enqueued': False, 'cancelled_callbacks': len(pending)}


def completed_cleanup(report):
    from shared import db
    case = report['fixture']
    with db.tx() as cur:
        cur.execute('SELECT owner_id,is_deleted,deletion_state,lease,director_turn_id FROM conversations WHERE id=%s FOR UPDATE', (case['cid'],))
        row = cur.fetchone()
        require(row and row['owner_id'] == case['uid'], 'Original cleanup owner differs')
        cur.execute('SELECT state FROM conversation_deletion_jobs WHERE conversation_id=%s AND is_deleted=0', (case['cid'],))
        job = cur.fetchone()
        if not (job and job['state'] == 'done' and row['is_deleted'] and row['deletion_state'] == 'deleted'):
            return False
        require(row['lease'] is None and row['director_turn_id'] is None, 'Original director was not released')
        cur.execute('SELECT id FROM conversations WHERE owner_id=%s ORDER BY is_deleted,created_at,id LIMIT 2', (case['uid'],))
        require([item['id'] for item in cur.fetchall()] == [case['cid']], 'Test account owns another conversation')
        cur.execute('UPDATE accounts SET is_deleted=1,mtime=NOW(6) WHERE id=%s AND username=%s',
                    (case['uid'], 'real-material-' + case['uid'][:12]))
        require(cur.rowcount in (0, 1), 'Unexpected account cleanup scope')
    return True


def cleanup(report, *, timeout=300):
    begin_cleanup(report)
    deadline = time.monotonic() + timeout
    while True:
        if completed_cleanup(report):
            return {'cleanup_complete': True, 'conversation_id': report['fixture']['cid']}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {'cleanup_complete': False, 'reason': 'original_background_deletion_pending',
                    'conversation_id': report['fixture']['cid']}
        time.sleep(min(2, remaining))
