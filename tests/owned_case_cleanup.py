"""Owned acceptance cleanup: submit once, observe exact background job, retain on doubt."""
import json
import re
import time

from shared import db

ID = re.compile(r'[0-9a-f]{32}')
PREFIXES = ('real-user-', 'real-browser-', 'real-material-')


class CleanupIncomplete(RuntimeError):
    pass


def valid(case):
    return (isinstance(case, dict) and all(isinstance(case.get(k), str) and ID.fullmatch(case[k])
            for k in ('uid', 'cid')) and isinstance(case.get('username'), str)
            and len(case['username']) <= 64 and case['username'].startswith(PREFIXES))


def owned(case):
    if not valid(case):
        return False
    with db.tx() as cur:
        cur.execute('SELECT owner_id FROM conversations WHERE id=%s', (case['cid'],))
        parent = cur.fetchone()
        cur.execute('SELECT id FROM accounts WHERE id=%s AND username=%s', (case['uid'], case['username']))
        return bool(parent and parent['owner_id'] == case['uid'] and cur.fetchone())


def wait_done(case, *, timeout=300, interval=2):
    if not 0 <= timeout <= 300 or not .01 <= interval <= 5:
        raise ValueError('Invalid bounded cleanup wait')
    if not owned(case):
        return False
    deadline = time.monotonic() + timeout
    for _ in range(151):
        with db.tx() as cur:
            cur.execute('SELECT state FROM conversation_deletion_jobs WHERE conversation_id=%s AND is_deleted=0',
                        (case['cid'],))
            row = cur.fetchone()
        if row and row['state'] == 'done':
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))
    return False


def archive_account(case):
    """Caller has revoked its original HTTP session, or created no session at all."""
    if not valid(case):
        return False
    with db.tx() as cur:
        cur.execute('SELECT owner_id,is_deleted,deletion_state,lease,director_turn_id FROM conversations '
                    'WHERE id=%s FOR UPDATE', (case['cid'],))
        parent = cur.fetchone()
        if (not parent or parent['owner_id'] != case['uid'] or not parent['is_deleted']
                or parent['deletion_state'] != 'deleted' or parent['lease'] or parent['director_turn_id']):
            return False
        cur.execute('SELECT state FROM conversation_deletion_jobs WHERE conversation_id=%s AND is_deleted=0',
                    (case['cid'],))
        job = cur.fetchone()
        if not job or job['state'] != 'done':
            return False
        cur.execute('SELECT id FROM conversations FORCE INDEX (ix_owner_created) WHERE owner_id=%s '
                    'ORDER BY is_deleted,created_at,id LIMIT 2', (case['uid'],))
        if list(cur.fetchall()) != [{'id': case['cid']}]:
            return False
        cur.execute('SELECT id FROM accounts WHERE id=%s AND username=%s FOR UPDATE',
                    (case['uid'], case['username']))
        if not cur.fetchone():
            return False
        cur.execute('UPDATE accounts SET is_deleted=1,mtime=NOW(6) WHERE id=%s AND username=%s AND is_deleted=0',
                    (case['uid'], case['username']))
    return True


def finish(case, *, request_delete=None, revoke_session=None, session_revoked=False, timeout=300, interval=2):
    """No retry of DELETE/logout, no global worker, no task cancellation."""
    result = {'cleanup_complete': False, 'conversation_id': (case or {}).get('cid'), 'reason': 'fixture_identity'}
    try:
        if not owned(case):
            return result
        if request_delete is not None:
            status = request_delete()
            if status not in (200, 404):
                return {**result, 'reason': 'delete_rejected', 'http_status': status}
        if not wait_done(case, timeout=timeout, interval=interval):
            return {**result, 'reason': 'deletion_incomplete'}
        if revoke_session is not None:
            status = revoke_session()
            if status != 200:
                return {**result, 'reason': 'logout_incomplete', 'http_status': status}
            session_revoked = True
        if not session_revoked:
            return {**result, 'reason': 'session_not_revoked'}
        complete = archive_account(case)
        return {**result, 'cleanup_complete': complete, 'reason': 'done' if complete else 'completion_changed'}
    except Exception as error:
        return {**result, 'reason': 'cleanup_unknown', 'error_type': type(error).__name__}


def report(result, *, original_failure=False):
    print(json.dumps({'event': 'real_case.cleanup', **result}, ensure_ascii=False), flush=True)
    if not result['cleanup_complete'] and not original_failure:
        raise CleanupIncomplete('Owned cleanup incomplete: ' + result['reason'])
    return result['cleanup_complete']
