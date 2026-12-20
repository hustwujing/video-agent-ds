"""Durable director model intent, scoped to the actual consumed user input."""
import re

from . import db, telemetry as obs
from .errors import Failure
from .runtime_config import value


class Rejected(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def reserve(session_id, lease, input_id, request_hash):
    if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', session_id):
        raise Rejected(400, 'director_model_scope_invalid')
    if any(not isinstance(x, str) or not re.fullmatch(r'[0-9a-f]{32}', x) for x in (lease, input_id)):
        raise Rejected(400, 'director_model_scope_invalid')
    if not re.fullmatch(r'[0-9a-f]{64}', request_hash):
        raise ValueError('Invalid model request hash')
    with db.tx() as cur:
        cur.execute('SELECT conversation_id FROM turns WHERE id=%s AND is_deleted=0', (input_id,))
        identity = cur.fetchone()
        if not identity:
            raise Rejected(400, 'director_model_scope_invalid')
        cid = identity['conversation_id']
        try:
            conversation = db.fence(cur, cid, lease)
        except db.LeaseLost:
            raise Rejected(400, 'director_model_scope_invalid') from None
        cur.execute('SELECT status,cancel_requested,origin_turn_id FROM turns '
                    'WHERE id=%s AND conversation_id=%s AND is_deleted=0 FOR UPDATE', (input_id, cid))
        turn = cur.fetchone()
        if (not turn or turn['status'] != 'running' or turn['cancel_requested']
                or conversation['director_cancel_requested'] or conversation['session_id'] != session_id
                or conversation['director_turn_id'] not in {input_id, turn['origin_turn_id']}):
            raise Rejected(400, 'director_model_scope_invalid')
        cur.execute("SELECT id FROM director_model_requests FORCE INDEX(ix_director_model_input_state) "
                    "WHERE input_id=%s AND state IN ('started','unknown','expired_unknown') LIMIT 1", (input_id,))
        if cur.fetchone():
            raise Rejected(400, 'director_model_outcome_unknown')
        cur.execute('SELECT state FROM director_model_requests FORCE INDEX(ix_director_model_hash) '
                    'WHERE input_id=%s AND request_hash=%s ORDER BY id DESC LIMIT 1', (input_id, request_hash))
        prior = cur.fetchone()
        if prior and prior['state'] != 'rejected':
            raise Rejected(400, 'director_model_duplicate')
        limit = value('DSH_MODEL_REQUEST_LIMIT')
        cur.execute('SELECT COUNT(*) AS n FROM (SELECT id FROM director_model_requests FORCE INDEX(ix_director_model_input) '
                    'WHERE input_id=%s LIMIT %s) AS bounded', (input_id, limit))
        if cur.fetchone()['n'] >= limit:
            raise Rejected(400, 'director_model_budget_exhausted')
        # READ COMMITTED sees the preceding holder's committed reservation.
        # Never queue a global slot holder behind another session's row locks.
        cur.execute("SELECT id FROM director_model_capacity WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
        if not cur.fetchone():
            raise RuntimeError('Missing director model admission authority')
        cur.execute('SELECT 1 FROM conversations WHERE id=%s AND lease=%s AND lease_until>NOW(6)', (cid,lease))
        if not cur.fetchone():
            raise Rejected(400, 'director_model_scope_invalid')
        limit = value('DSH_MODEL_INFLIGHT_LIMIT')
        cur.execute("SELECT COUNT(*) AS n FROM (SELECT id FROM director_model_requests FORCE INDEX(ix_director_model_pending) "
                    "WHERE state IN ('started','unknown') LIMIT %s) AS bounded", (limit,))
        if cur.fetchone()['n'] >= limit:
            raise Rejected(429, 'director_model_capacity')
        request_id = db.ident()
        cur.execute('INSERT INTO director_model_requests(request_id,conversation_id,input_id,lease_token,request_hash,'
                    'state,unconfirmed_until) VALUES(%s,%s,%s,%s,%s,\'started\',NOW(6)+INTERVAL %s SECOND)',
                    (request_id,cid,input_id,lease,request_hash,value('DSH_MODEL_UNKNOWN_RELEASE_SECONDS')))
    return {'request_id':request_id,'conversation_id':cid,'turn_id':input_id}


def finish(request_id, state, error_code=None):
    if request_id is None:
        return
    if state not in {'completed','rejected','unknown'}:
        raise ValueError('Invalid director model outcome')
    with db.tx() as cur:
        cur.execute('SELECT id,state,input_id FROM director_model_requests WHERE request_id=%s FOR UPDATE', (request_id,))
        row = cur.fetchone()
        if not row:
            raise RuntimeError('Missing original director model request')
        if row['state'] in {'completed','rejected','expired_unknown'}:
            return
        cur.execute('UPDATE director_model_requests SET state=%s,error_code=%s WHERE id=%s', (state,error_code,row['id']))
    obs.event('director.model_result',model_request_id=request_id,turn_id=row['input_id'],status=state,error_code=error_code,
              error_phase='model_request' if error_code else None,
              reason='original_model_request_'+state if error_code else None,
              side_effect_state='none' if state=='rejected' else state, model_completed=state=='completed')


def record_identity(request_id, provider_id):
    if request_id is None or not isinstance(provider_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',provider_id):
        return
    with db.tx() as cur:
        cur.execute('UPDATE director_model_requests SET provider_request_id=COALESCE(provider_request_id,%s) '
                    'WHERE request_id=%s', (provider_id,request_id))


def expire_one():
    with db.tx() as cur:
        probe="(SELECT id,request_id,input_id,unconfirmed_until FROM director_model_requests FORCE INDEX(ix_director_model_expiry) WHERE state=%s AND unconfirmed_until<=NOW(6) ORDER BY unconfirmed_until,id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        cur.execute(probe+' UNION ALL '+probe,('started','unknown'))
        row=min(cur.fetchall(),key=lambda row:(row['unconfirmed_until'],row['id']),default=None)
        if not row:
            return False
        cur.execute("UPDATE director_model_requests SET state='expired_unknown',review_at=NOW(6),"
                    "error_code='director_model_outcome_unknown' WHERE id=%s", (row['id'],))
    obs.event('director.model_occupancy_expired',model_request_id=row['request_id'],turn_id=row['input_id'],
              side_effect_state='unknown',local_occupancy_released=True)
    return True


def unresolved_failure(input_id):
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute("SELECT request_id FROM director_model_requests FORCE INDEX(ix_director_model_input_state) "
                    "WHERE input_id=%s AND state IN ('started','unknown','expired_unknown') LIMIT 1", (input_id,))
        row = cur.fetchone()
    if row:
        return Failure('director_model_outcome_unknown','本次模型请求结果未能确认','model_request',
                       '原请求已保留供核对，系统不会自动重复提交',False,'unknown')
    return None


def execution_failure(conversation_id, lease):
    """One bounded lookup covers root and actual appended input identities."""
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute("SELECT request_id,input_id FROM director_model_requests FORCE INDEX(ix_director_model_execution) "
                    "WHERE conversation_id=%s AND lease_token=%s AND state IN ('started','unknown','expired_unknown') "
                    'LIMIT 1', (conversation_id,lease))
        row = cur.fetchone()
    if not row:
        return None
    obs.event('director.model_execution_unresolved', conversation_id=conversation_id,
              turn_id=row['input_id'],model_request_id=row['request_id'])
    return Failure('director_model_outcome_unknown','本次模型请求结果未能确认','model_request',
                   '原请求已保留供核对，系统不会自动重复提交',False,'unknown')
