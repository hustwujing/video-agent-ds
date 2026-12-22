"""Durable sandbox-model intent, conservative occupancy and once-only settlement."""
import re

from . import db, telemetry as obs
from .runtime_config import value


class Rejected(RuntimeError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status,self.code=status,code


class BudgetRejected(Rejected):
    """Carry only the locked counters out of the transaction for diagnostics."""

    def __init__(self, code, budget, *, input_estimate=0, output_floor=0):
        super().__init__(429, code)
        self.requests_left = budget['requests_left']
        self.budget_left = budget['tokens_left']
        self.input_estimate = input_estimate
        self.output_floor = output_floor


def reserve(job_id, execution_id, digest, input_tokens, maximum, *, harness, request_hash, count_only=False):
    if harness not in {'deepseek','claude','codex'}:raise ValueError('Invalid model harness')
    if not re.fullmatch(r'[0-9a-f]{64}',request_hash):raise ValueError('Invalid request hash')
    with db.tx() as cur:
        cur.execute('SELECT requests_left,tokens_left,conversation_id FROM sandbox_agent_jobs '
                    'WHERE job_id=%s AND execution_id=%s AND capability_hash=%s AND auth_harness=%s '
                    'AND auth_expires_at>UNIX_TIMESTAMP() AND is_deleted=0 FOR UPDATE',
                    (job_id,execution_id,digest,harness))
        budget=cur.fetchone()
        if budget is None:raise Rejected(401,'invalid_capability')
        if not count_only:
            pending="(SELECT id FROM model_gateway_requests FORCE INDEX(ix_gateway_job_state) WHERE job_id=%s AND state=%s LIMIT 1)"
            cur.execute(' UNION ALL '.join([pending]*3),
                        (job_id,'started',job_id,'unknown',job_id,'expired_unknown'))
            if cur.fetchone():raise Rejected(409,'model_outcome_unknown')
            cur.execute('SELECT state FROM model_gateway_requests WHERE execution_id=%s AND request_hash=%s '
                        'ORDER BY id DESC LIMIT 1',(execution_id,request_hash))
            prior=cur.fetchone()
            if prior and prior['state']!='rejected':raise Rejected(409,'model_request_duplicate')
        if budget['requests_left'] <= 0:
            raise BudgetRejected('model_budget_exhausted', budget)
        amount=0
        if not count_only:
            remaining=budget['tokens_left']-input_tokens
            output_floor = min(maximum, 1024)
            if remaining < output_floor:
                raise BudgetRejected('model_context_over_budget', budget,
                                     input_estimate=input_tokens, output_floor=output_floor)
            maximum=min(maximum,remaining);amount=input_tokens+maximum
        request_id=None
        if not count_only:
            # Wait for this job's budget before taking the cluster mutex.
            cur.execute("SELECT id FROM model_gateway_capacity WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
            if not cur.fetchone():raise RuntimeError('Missing model admission authority')
            limit=value('GATEWAY_INFLIGHT_LIMIT')
            pending="(SELECT id FROM model_gateway_requests FORCE INDEX(ix_gateway_pending) WHERE state=%s LIMIT %s)"
            cur.execute('SELECT COUNT(*) AS n FROM ('+pending+' UNION ALL '+pending+') AS bounded',('started',limit,'unknown',limit))
            if cur.fetchone()['n']>=limit:raise Rejected(429,'model_capacity')
            request_id=db.ident()
            cur.execute('INSERT INTO model_gateway_requests(request_id,job_id,conversation_id,execution_id,harness,'
                        'request_hash,state,reserved_tokens,unconfirmed_until) '
                        "VALUES(%s,%s,%s,%s,%s,%s,'started',%s,NOW(6)+INTERVAL %s SECOND)",
                        (request_id,job_id,budget['conversation_id'],execution_id,harness,request_hash,amount,
                         value('GATEWAY_'+harness.upper()+'_UNKNOWN_RELEASE_SECONDS')))
        cur.execute('UPDATE sandbox_agent_jobs SET requests_left=requests_left-1,tokens_left=tokens_left-%s '
                    'WHERE job_id=%s AND auth_expires_at>UNIX_TIMESTAMP() AND is_deleted=0',(amount,job_id))
        if cur.rowcount != 1:
            # A capability may expire while waiting. Roll back the intent too.
            raise Rejected(401, 'invalid_capability')
    return {'request_id':request_id,'reserved_tokens':amount,'allowed_output':maximum}


def finish(request_id, *, state, actual_tokens=None, error_code=None):
    if request_id is None:return
    if state not in {'completed','rejected','unknown'}:raise ValueError('Invalid model outcome')
    if actual_tokens is not None and (type(actual_tokens) is not int or actual_tokens<0):
        raise ValueError('Invalid model usage')
    with db.tx() as cur:
        cur.execute('SELECT job_id FROM model_gateway_requests WHERE request_id=%s',(request_id,))
        identity=cur.fetchone()
        if not identity:raise RuntimeError('Missing original model request')
        # Preserve job-wide accounting across user revisions, without granting
        # old requests any permission to execute or rewrite the current scope.
        cur.execute('SELECT pk_id FROM sandbox_agent_jobs WHERE job_id=%s FOR UPDATE',(identity['job_id'],))
        budget=cur.fetchone()
        cur.execute('SELECT * FROM model_gateway_requests WHERE request_id=%s FOR UPDATE',(request_id,))
        row=cur.fetchone()
        if row['state'] == 'rejected':
            return
        if row['state'] == 'completed':
            # Only the original, previously unpriced completion can settle late.
            if row['actual_tokens'] is not None or state != 'completed' or actual_tokens is None:
                return
        if row['state']=='expired_unknown':
            if actual_tokens is not None:
                cur.execute('UPDATE model_gateway_requests SET actual_tokens=COALESCE(actual_tokens,%s) WHERE id=%s',
                            (actual_tokens,row['id']))
            return
        if state=='unknown':actual_tokens=None
        if actual_tokens is not None and budget:
            cur.execute('UPDATE sandbox_agent_jobs SET tokens_left=GREATEST(0,tokens_left+%s) '
                        'WHERE job_id=%s',(row['reserved_tokens']-actual_tokens,row['job_id']))
        cur.execute('UPDATE model_gateway_requests SET state=%s,actual_tokens=%s,error_code=%s WHERE id=%s',
                    (state,actual_tokens,error_code,row['id']))
    obs.event('sandbox.model_result',job_id=row['job_id'],execution_id=row['execution_id'],
              model_request_id=request_id,status=state,actual_tokens=actual_tokens,error_code=error_code)


def unknown_cause(job_id, execution_id):
    """One outstanding paid request per job. Never infer a cause from another revision."""
    if not execution_id:
        return None
    probe = ("(SELECT execution_id,error_code FROM model_gateway_requests FORCE INDEX(ix_gateway_job_state) "
             "WHERE job_id=%s AND state=%s LIMIT 1)")
    with db.tx() as cur:
        cur.execute(probe + " UNION ALL " + probe, (job_id, 'unknown', job_id, 'expired_unknown'))
        rows = cur.fetchall()
    if len(rows) == 1 and rows[0]['execution_id'] == execution_id:
        return rows[0]['error_code']
    return None


def expire_one():
    with db.tx() as cur:
        probe="(SELECT id,job_id,request_id,unconfirmed_until FROM model_gateway_requests FORCE INDEX(ix_gateway_expiry) WHERE state=%s AND unconfirmed_until<=NOW(6) ORDER BY unconfirmed_until,id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        cur.execute(probe+' UNION ALL '+probe,('started','unknown'))
        row=min(cur.fetchall(),key=lambda row:(row['unconfirmed_until'],row['id']),default=None)
        if not row:return False
        cur.execute("UPDATE model_gateway_requests SET state='expired_unknown',review_at=NOW(6),"
                    "error_code=COALESCE(error_code,'model_outcome_unknown') WHERE id=%s",(row['id'],))
    obs.event('sandbox.model_occupancy_expired',job_id=row['job_id'],model_request_id=row['request_id'],
              side_effect_state='unknown',local_occupancy_released=True)
    return True


def record_identity(request_id, provider_id):
    if request_id is None or not isinstance(provider_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',provider_id):return
    with db.tx() as cur:
        cur.execute('UPDATE model_gateway_requests SET provider_request_id=COALESCE(provider_request_id,%s) WHERE request_id=%s',
                    (provider_id,request_id))
