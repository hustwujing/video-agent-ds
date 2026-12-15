"""Durable, bounded model attempts for discovery; unknown requests never replay."""
import os
import re
from threading import Lock
from contextvars import ContextVar
from time import monotonic
from typing import Callable, Any

from . import db, media
from .errors import Cancelled, Failure, OperationError
from .media_queue import DISCOVERY_KINDS
from .runtime_config import value


_analysis_submission = Lock()
_request_deadline = ContextVar('discovery_request_deadline', default=None)

MAX_CALLS = 3
MAX_REQUEST_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
MAX_OUTPUT_TOKENS = 4096


def remaining_timeout(maximum):
    deadline = _request_deadline.get()
    remaining = maximum if deadline is None else min(maximum, deadline - monotonic())
    if remaining <= 0:
        raise OperationError(Failure('discovery_timeout', '本次分析已达到执行期限',
                                     'reference_research', '请查看原任务与已返回结果'))
    return remaining


def unresolved() -> OperationError:
    return OperationError(Failure(
        'discovery_model_unknown', '检索模型的原请求尚未确认结果', 'reference_research',
        '已保留原请求编号；先核对原请求，不自动重复调用', False, 'unknown'))


def reserve(job: dict, kind: str, payload: dict) -> tuple[str | None, Any]:
    if kind not in {'responses', 'image_filter', 'reference_analysis'}:
        raise ValueError('Unknown discovery model operation')
    if len(db.encode(payload).encode()) > MAX_REQUEST_BYTES:
        raise ValueError('检索模型输入超过字节上限')
    tokens = payload.get('max_output_tokens', payload.get('max_tokens'))
    if type(tokens) is not int or not 1 <= tokens <= MAX_OUTPUT_TOKENS:
        raise ValueError('检索模型输出额度无效')
    key = db.fingerprint([kind, payload])
    with db.tx() as cur:
        cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s AND is_deleted=0', (job['id'],))
        parent = cur.fetchone()
        if not parent:
            raise db.LeaseLost()
        cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE', (parent['conversation_id'],))
        if not cur.fetchone():
            raise db.LeaseLost()
        current = media.owned(cur, job, lock=True)
        analysis = current['kind'] == 'reference_analyze'
        if (current['kind'] not in DISCOVERY_KINDS | {'reference_analyze'} or current['status'] != 'running'
                or (kind == 'reference_analysis') != analysis):
            raise db.LeaseLost()
        if current['cancel_requested']:
            raise Cancelled()
        maximum = value('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT') if analysis else MAX_CALLS
        cur.execute('SELECT request_key,call_key,state,response,error FROM discovery_model_attempts '
                    'WHERE job_id=%s ORDER BY id LIMIT %s FOR UPDATE', (job['id'], maximum + 1))
        attempts = cur.fetchall()
        for attempt in attempts:
            if attempt['call_key'] != key:
                continue
            if attempt['state'] == 'completed':
                return None, db.decode(attempt['response'])
            if attempt['state'] == 'failed':
                failure = db.decode(attempt['error'])
                raise OperationError(Failure(**{name: failure[name] for name in Failure.__dataclass_fields__}))
            raise unresolved()
        blocked = {'started', 'unknown', 'expired_unknown'}
        if any(attempt['state'] in blocked for attempt in attempts):
            raise unresolved()
        if len(attempts) >= maximum:
            raise OperationError(Failure('discovery_model_budget', '本次检索已达到模型调用上限',
                                         'reference_research', '请查看已有候选，或明确发起新的检索'))
        clock_started = monotonic()
        limit = value('REFERENCE_ANALYSIS_TIMEOUT_SECONDS' if analysis else 'DISCOVERY_TIMEOUT_SECONDS')
        cur.execute('SELECT %s-TIMESTAMPDIFF(MICROSECOND,started_at,NOW(6))/1000000 AS remaining '
                    'FROM media_jobs WHERE id=%s', (limit, job['id']))
        remaining = cur.fetchone()['remaining']
        if remaining is None or remaining <= 0:
            raise OperationError(Failure('discovery_timeout', '本次素材检索已达到执行期限',
                                         'reference_research', '请查看原任务与已返回结果'))
        job['_model_deadline'] = clock_started + float(remaining)
        # INSERT IGNORE takes a shared duplicate-key lock: competing callers
        # then upgrading it to FOR UPDATE deadlock. Acquire X directly.
        cur.execute("INSERT INTO media_admission(resource) VALUES('discovery_model') "
                    "ON DUPLICATE KEY UPDATE resource=resource")
        cur.execute("SELECT resource FROM media_admission WHERE resource='discovery_model' FOR UPDATE")
        inflight = value('DISCOVERY_MODEL_INFLIGHT_LIMIT')
        pending="(SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_pending) WHERE state=%s LIMIT %s)"
        cur.execute('SELECT COUNT(*) AS n FROM ('+pending+' UNION ALL '+pending+') AS bounded',('started',inflight,'unknown',inflight))
        if cur.fetchone()['n'] >= inflight:
            raise OperationError(Failure('discovery_model_busy', '检索模型暂时没有可用名额',
                                         'admission', '请稍后发起检索；原未决请求不会重复提交'))
        rate = value('DISCOVERY_MODEL_REQUESTS_PER_MINUTE')
        cur.execute('SELECT COUNT(*) AS n FROM (SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_rate) '
                    'WHERE ctime>=NOW(6)-INTERVAL 1 MINUTE LIMIT %s) AS bounded', (rate,))
        if cur.fetchone()['n'] >= rate:
            raise OperationError(Failure('discovery_model_rate_limit', '检索模型请求频率已达上限',
                                         'admission', '请稍后发起检索'))
        request_key = db.ident()
        cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,unconfirmed_until) "
                    "VALUES(%s,%s,%s,%s,%s,'started',%s,NOW(6)+INTERVAL %s SECOND)",
                    (parent['conversation_id'], job['id'], key, request_key, kind, tokens,value('DISCOVERY_MODEL_UNKNOWN_RELEASE_SECONDS')))
        return request_key, None


def receipt(job_id: str, request_key: str, *, result=None, failure: Failure | None = None) -> None:
    # A late response may settle its immutable request record after lease loss.
    # It settles only model capacity, never advances the job or publishes artifacts.
    state = ('unknown' if failure.side_effect_state == 'unknown' else 'failed') if failure else 'completed'
    encoded = db.encode(result) if failure is None else None
    if encoded is not None and len(encoded.encode()) > MAX_RESPONSE_BYTES:
        raise ValueError('检索模型结果超过持久化字节上限')
    with db.tx() as cur:
        if failure is None:
            # A late result remains evidence for the original request. Local
            # forced expiry is irreversible and cannot restart the parent job.
            cur.execute("UPDATE discovery_model_attempts SET response=COALESCE(response,%s) "
                        "WHERE job_id=%s AND request_key=%s AND state='expired_unknown'",
                        (encoded,job_id,request_key))
        cur.execute('UPDATE discovery_model_attempts SET state=%s,response=%s,error=%s '
                    "WHERE job_id=%s AND request_key=%s AND state IN ('started','unknown')",
                    (state, encoded, db.encode(failure.public()) if failure else None, job_id, request_key))


def unresolved_for_conversation(cur, cid):
    cur.execute("SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_conversation) "
                "WHERE conversation_id=%s AND state IN ('started','unknown') LIMIT 1", (cid,))
    return cur.fetchone() is not None


def invoke(kind: str, payload: dict, send: Callable[[str | None], Any]):
    if kind == 'reference_analysis':
        with _analysis_submission:
            return _invoke(kind, payload, send)
    return _invoke(kind, payload, send)


def _invoke(kind: str, payload: dict, send: Callable[[str | None], Any]):
    job_id = os.getenv('XIAOBAI_MEDIA_JOB_ID')
    if not job_id:
        return send(None)  # Offline source tests / local CLI; no production job.
    lease = os.getenv('XIAOBAI_MEDIA_JOB_LEASE', '')
    if not re.fullmatch(r'[0-9a-f]{32}', job_id) or not re.fullmatch(r'[0-9a-f]{32}', lease):
        raise db.LeaseLost()
    with db.tx() as cur:
        cur.execute('SELECT kind FROM media_jobs WHERE id=%s AND is_deleted=0', (job_id,))
        row = cur.fetchone()
    if not row:
        raise db.LeaseLost()
    if row['kind'] not in DISCOVERY_KINDS | {'reference_analyze'}:
        return send(None)
    job = {'id': job_id, 'lease': lease}
    request_key, cached = reserve(job, kind, payload)
    if request_key is None:
        return cached
    deadline_token = _request_deadline.set(job['_model_deadline'])
    try:
        result = send(request_key)
        receipt(job_id, request_key, result=result)
        return result
    except Exception as error:
        failure = error.failure if isinstance(error, OperationError) else Failure(
            'discovery_model_failed', '检索模型未返回可确认的完整结果', 'reference_research',
            '已保留原请求编号，请先核对原请求', False, 'unknown')
        try:
            receipt(job_id, request_key, failure=failure)
        except Exception as persistence_error:
            from . import telemetry as obs
            obs.event('discovery.receipt_unconfirmed', job_id=job_id, request_key=request_key,
                      error_type=type(persistence_error).__name__)
        raise
    finally:
        _request_deadline.reset(deadline_token)
