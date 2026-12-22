"""Durable, bounded model attempts for discovery; unknown requests never replay."""
import os
import logging
import re
from threading import Lock
from contextvars import ContextVar
from time import monotonic
from typing import Callable, Any

from . import db, telemetry as obs
from .admission import lock_resource
from .error_diagnostics import exception_details, report
from .errors import Cancelled, Failure, OperationError, safe_reason
from .media_queue import DISCOVERY_KINDS
from .runtime_config import value


_analysis_submission = Lock()
_request_deadline = ContextVar('discovery_request_deadline', default=None)
_request_identity = ContextVar('discovery_request_identity', default=None)
_completed_identity = ContextVar('completed_model_identity', default=None)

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


def active_request():
    """The original ledger request currently executing in this context."""
    return _request_identity.get()


def completed_request():
    return _completed_identity.get()


def review_error(failure, job_id=None, request_key=None, **counts):
    obs.event('video_review.request_rejected',job_id=job_id,request_key=request_key,
              error_code=failure.code,error_phase=failure.phase,reason=failure.code,
              side_effect_state=failure.side_effect_state,**counts)
    return OperationError(failure)


def unresolved(review=False, *, job_id=None, request_key=None, original_error=None) -> OperationError:
    recorded = db.decode(original_error) if original_error else None
    reason = safe_reason(recorded.get('message')) if isinstance(recorded,dict) else ''
    detail = '。原请求提示：' + reason if reason else ''
    if review:
        return review_error(Failure('video_review_unknown', '视频审片原请求结果尚未确认' + detail, 'video_review',
            '已保留原请求编号，停止自动重试；请先核对原请求', False, 'unknown'),
            job_id,request_key,used=1,limit=1)
    return OperationError(Failure(
        'discovery_model_unknown', '检索模型的原请求尚未确认结果' + detail, 'reference_research',
        '已保留原请求编号；先核对原请求，不自动重复调用', False, 'unknown'))


def reserve(job: dict, kind: str, payload: dict) -> tuple[str | None, Any]:
    if kind not in {'responses', 'image_filter', 'reference_analysis', 'video_review'}:
        raise ValueError('Unknown discovery model operation')
    if len(db.encode(payload).encode()) > MAX_REQUEST_BYTES:
        raise ValueError('检索模型输入超过字节上限')
    tokens = payload.get('max_output_tokens', payload.get('max_tokens'))
    token_limit = value('VIDEO_REVIEW_MAX_OUTPUT_TOKENS') if kind == 'video_review' else MAX_OUTPUT_TOKENS
    if type(tokens) is not int or not 1 <= tokens <= token_limit:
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
        # Bind the locked job to the parent just fenced. Only analysis needs
        # the frozen payload; the workspace and prior results stay in SQL.
        cur.execute("SELECT kind,status,cancel_requested,IF(kind='reference_analyze',payload,NULL) AS payload "
                    "FROM media_jobs WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0 "
                    "AND conversation_id=%s FOR UPDATE", (job['id'], job['lease'], parent['conversation_id']))
        current = cur.fetchone()
        if current is None:
            raise db.LeaseLost()
        analysis = current['kind'] == 'reference_analyze'
        review = current['kind'] == 'video_read'
        if (current['kind'] not in DISCOVERY_KINDS | {'reference_analyze', 'video_read'} or current['status'] != 'running'
                or (kind == 'reference_analysis') != analysis or (kind == 'video_review') != review):
            raise db.LeaseLost()
        if current['cancel_requested']:
            raise Cancelled()
        scope = None
        if analysis:
            from . import video_analysis
            scope = video_analysis.model_scope(current)
        maximum = 1 if review else (scope['model_call_limit'] if analysis else MAX_CALLS)
        cur.execute('SELECT request_key,call_key,state,response,error FROM discovery_model_attempts FORCE INDEX(idx_discovery_job) '
                    'WHERE job_id=%s ORDER BY id LIMIT %s FOR UPDATE', (job['id'], maximum + 1))
        attempts = cur.fetchall()
        for attempt in attempts:
            if attempt['call_key'] != key:
                continue
            if attempt['state'] == 'completed':
                job['_original_request_key'] = attempt['request_key']
                return None, db.decode(attempt['response'])
            if attempt['state'] == 'failed':
                failure = db.decode(attempt['error'])
                raise OperationError(Failure(**{name: failure[name] for name in Failure.__dataclass_fields__}))
            raise unresolved(review,job_id=job['id'],request_key=attempt['request_key'],
                             original_error=attempt['error'])
        blocked = {'started', 'unknown', 'expired_unknown'}
        if any(attempt['state'] in blocked for attempt in attempts):
            original=next(attempt for attempt in attempts if attempt['state'] in blocked)
            raise unresolved(review,job_id=job['id'],request_key=original['request_key'],
                             original_error=original['error'])
        if scope and scope.get('recovery_only'):
            raise video_analysis.failure('video_analysis_recovery_request_missing',
                '原解析请求或输入无法准确匹配，已停止恢复；不会重新调用模型', effect='completed')
        slot_path = video_analysis.reserve_slot(cur, current, payload, key, scope) if analysis else None
        if len(attempts) >= maximum:
            if review:
                effect = ('completed' if any(row['state'] == 'completed' for row in attempts) else
                          (db.decode(attempts[0]['error']) or {}).get('side_effect_state', 'unknown'))
                raise review_error(Failure('video_review_request_exists', '本次审片已有原模型请求', 'video_review',
                    '保留原结果，不切换模型或重复发送；如需另一次审片请明确新建任务', False, effect),
                    job['id'],attempts[0]['request_key'],used=len(attempts),limit=maximum)
            raise OperationError(Failure('discovery_model_budget', '本次检索已达到模型调用上限',
                                         'reference_research', '请查看已有候选，或明确发起新的检索'))
        clock_started = monotonic()
        limit = value('VIDEO_REVIEW_TIMEOUT_SECONDS' if review else
                      'REFERENCE_ANALYSIS_TIMEOUT_SECONDS' if analysis else 'DISCOVERY_TIMEOUT_SECONDS')
        cur.execute('SELECT %s-TIMESTAMPDIFF(MICROSECOND,started_at,NOW(6))/1000000 AS remaining '
                    'FROM media_jobs WHERE id=%s', (limit, job['id']))
        remaining = cur.fetchone()['remaining']
        if remaining is None or remaining <= 0:
            if review:
                raise review_error(Failure('video_review_deadline', '本次视频审片已达到执行期限', 'video_review',
                    '本次模型请求未发送，请查看原任务与媒体准备耗时'),job['id'],
                    remaining_ms=max(0,int((remaining or 0)*1000)),limit=limit)
            raise OperationError(Failure('discovery_timeout', '本次素材检索已达到执行期限',
                                         'reference_research', '请查看原任务与已返回结果'))
        job['_model_deadline'] = clock_started + float(remaining)
        def busy(**counts):
            if review:
                raise review_error(Failure('video_review_busy', '视频审片模型暂时没有可用名额', 'admission',
                    '本次审片请求尚未发送，请等待已有请求结束后再决定是否发起新的审片'), job['id'], **counts)
            raise OperationError(Failure('discovery_model_busy', '检索模型暂时没有可用名额',
                                         'admission', '请稍后发起检索；原未决请求不会重复提交'))

        if not lock_resource(cur, 'discovery_model'):
            busy()
        inflight = value('DISCOVERY_MODEL_INFLIGHT_LIMIT')
        pending="(SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_pending) WHERE state=%s LIMIT %s)"
        cur.execute('SELECT COUNT(*) AS n FROM ('+pending+' UNION ALL '+pending+') AS bounded',('started',inflight,'unknown',inflight))
        pending_count=cur.fetchone()['n']
        if pending_count >= inflight:
            busy(used=pending_count, limit=inflight)
        rate = value('DISCOVERY_MODEL_REQUESTS_PER_MINUTE')
        cur.execute('SELECT COUNT(*) AS n FROM (SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_rate) '
                    'WHERE ctime>=NOW(6)-INTERVAL 1 MINUTE LIMIT %s) AS bounded', (rate,))
        recent_count=cur.fetchone()['n']
        if recent_count >= rate:
            if review:
                raise review_error(Failure('video_review_rate_limit','视频审片模型请求频率已达上限','admission',
                    '本次审片请求尚未发送，请稍后明确发起新的审片'),job['id'],used=recent_count,limit=rate)
            raise OperationError(Failure('discovery_model_rate_limit', '检索模型请求频率已达上限',
                                         'admission', '请稍后发起检索'))
        request_key = db.ident()
        if slot_path:
            cur.execute('UPDATE media_jobs SET payload=JSON_SET(payload,%s,%s) WHERE id=%s AND lease=%s',
                        (slot_path, key, job['id'], job['lease']))
        cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,unconfirmed_until) "
                    "VALUES(%s,%s,%s,%s,%s,'started',%s,NOW(6)+INTERVAL %s SECOND)",
                    (parent['conversation_id'], job['id'], key, request_key, kind, tokens,value('DISCOVERY_MODEL_UNKNOWN_RELEASE_SECONDS')))
    if review:
        obs.event('video_review.request_reserved',job_id=job['id'],request_key=request_key,
                  used=1,limit=1,output_budget=tokens,remaining_ms=max(0,int((job['_model_deadline']-monotonic())*1000)))
    return request_key, None


def receipt(job_id: str, request_key: str, *, result=None, failure: Failure | None = None) -> None:
    # A late response may settle its immutable request record after lease loss.
    # It settles only model capacity, never advances the job or publishes artifacts.
    encoded = db.encode(result) if failure is None else None
    if encoded is not None and len(encoded.encode()) > MAX_RESPONSE_BYTES:
        raise ValueError('检索模型结果超过持久化字节上限')
    with db.tx() as cur:
        if failure is None:
            # Keep the original error and terminal state when expiry won.
            # MySQL evaluates single-table assignments from left to right.
            cur.execute("UPDATE discovery_model_attempts FORCE INDEX(uk_discovery_request) SET "
                        "response=%s,error=IF(state='expired_unknown',error,NULL),"
                        "state=IF(state='expired_unknown',state,'completed') "
                        "WHERE job_id=%s AND request_key=%s AND (state IN ('started','unknown') "
                        "OR (state='expired_unknown' AND response IS NULL))", (encoded, job_id, request_key))
        else:
            state = 'unknown' if failure.side_effect_state == 'unknown' else 'failed'
            cur.execute("UPDATE discovery_model_attempts FORCE INDEX(uk_discovery_request) SET "
                        "state=%s,response=NULL,error=%s WHERE job_id=%s AND request_key=%s "
                        "AND state IN ('started','unknown')",
                        (state, db.encode(failure.public()), job_id, request_key))


def unresolved_for_conversation(cur, cid):
    cur.execute("SELECT id FROM ((SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_conversation) "
                "WHERE conversation_id=%s AND state='started' LIMIT 1) UNION ALL "
                "(SELECT id FROM discovery_model_attempts FORCE INDEX(idx_discovery_conversation) "
                "WHERE conversation_id=%s AND state='unknown' LIMIT 1)) AS bounded LIMIT 1", (cid,cid))
    return cur.fetchone() is not None


def invoke(kind: str, payload: dict, send: Callable[[str | None], Any]):
    if kind == 'reference_analysis':
        with _analysis_submission:
            return _invoke(kind, payload, send)
    return _invoke(kind, payload, send)


def _invoke(kind: str, payload: dict, send: Callable[[str | None], Any]):
    _completed_identity.set(None)
    job_id = os.getenv('XIAOBAI_MEDIA_JOB_ID')
    if not job_id:
        if kind == 'video_review':
            raise OperationError(Failure('video_review_job_required', '视频审片需要原后台任务身份', 'authorization',
                '通过视频审片工具提交任务；离线检查只能使用明确的离线模式'))
        return send(None)  # Offline source tests / local CLI; no production job.
    lease = os.getenv('XIAOBAI_MEDIA_JOB_LEASE', '')
    if not re.fullmatch(r'[0-9a-f]{32}', job_id) or not re.fullmatch(r'[0-9a-f]{32}', lease):
        raise db.LeaseLost()
    if kind != 'video_review':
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
        _completed_identity.set((job_id,kind,job['_original_request_key']))
        if kind == 'responses':
            from .vision import validate_response
            validate_response(cached)
        return cached
    deadline_token = _request_deadline.set(job['_model_deadline'])
    identity_token = _request_identity.set((kind, request_key))
    received = False
    try:
        result = send(request_key)
        received = True
        receipt(job_id, request_key, result=result)
        _completed_identity.set((job_id,kind,request_key))
        return result
    except Exception as error:
        failure = error.failure if isinstance(error, OperationError) else (Failure(
            'video_review_failed', '视频审片原请求未返回可确认的完整结果', 'video_review',
            '已保留原请求编号，停止自动重试；请先核对原请求', False, 'unknown') if kind=='video_review' else Failure(
            'discovery_model_failed', '检索模型未返回可确认的完整结果', 'reference_research',
            '已保留原请求编号，请先核对原请求', False, 'unknown'))
        if kind != 'video_review':
            if received:
                failure = Failure('discovery_receipt_failed', '模型已返回，原回执保存发生异常',
                    'result_storage', '请核对原任务的保存结果，不要重新调用模型', False, 'completed')
            elif not isinstance(error, OperationError):
                if isinstance(error, TimeoutError):
                    failure = Failure('discovery_model_timeout','等待检索模型响应超时，原请求结果尚未确认',
                        'reference_research','请核对原请求，不自动重发',False,'unknown')
                elif isinstance(error, (ValueError, KeyError, TypeError)):
                    failure = Failure('discovery_response_invalid','检索模型响应未通过解析，原请求结果尚未确认',
                        'result_validation','请核对原请求，不自动重发',False,'unknown')
            report('discovery.request_failed', level=logging.ERROR, job_id=job_id, request_key=request_key,
                   error_code=failure.code, error_phase=failure.phase, side_effect_state=failure.side_effect_state,
                   error_type=type(error).__name__, reason=failure.code, **exception_details(error))
        if kind=='video_review' and received:
            failure=Failure('video_review_receipt_failed','审片模型已返回，原回执保存发生异常','result_storage',
                '保留原请求编号，核对原回执；不得重新调用模型',False,'completed')
        if kind=='video_review' and failure.code.startswith('vision_'):
            messages={'vision_timeout':'视频审片等待模型结果超时','vision_unavailable':'视频审片服务尚未配置',
                      'vision_access_denied':'视频审片服务拒绝访问','vision_model_unavailable':'视频审片模型暂不可用',
                      'vision_busy':'视频审片服务繁忙',
                      'vision_output_truncated':'视频审片模型已结束，但输出被截断',
                      'vision_content_filtered':'视频审片模型输出被内容策略拦截',
                      'vision_response_failed':'视频审片模型返回了失败回执（HTTP 200）',
                      'vision_response_refused':'视频审片模型明确拒绝了本次请求',
                      'vision_finish_failed':'视频审片模型返回错误或不支持的结束标记',
                      'vision_stream_interrupted':'视频审片响应流在结束标记前中断',
                      'vision_stream_failed':'视频审片响应流中断，原请求结果尚未确认'}
            message = messages.get(failure.code,'视频审片原请求未返回可确认的完整结果')
            guidance = '已保留原请求编号，停止自动重试；请先核对原请求'
            status = getattr(error, 'http_status', None)
            if type(status) is int and 100 <= status <= 599:
                from .vision import gateway_reason
                message = f'{gateway_reason(status) or message}（HTTP {status}）'
                guidance = '请提供排查编号以核对原请求，未自动重发或切换模型'
            failure=Failure(failure.code.replace('vision_','video_review_',1),
                message,'video_review',guidance,False,failure.side_effect_state)
        if kind=='video_review':
            obs.event('video_review.request_failed',level=logging.ERROR,job_id=job_id,request_key=request_key,
                      error_code=failure.code,error_phase=failure.phase,reason=failure.code,
                      error_type=type(error).__name__,side_effect_state=failure.side_effect_state,used=1,limit=1)
        try:
            if received and (kind == 'video_review' or not isinstance(error,(ValueError,TypeError,OverflowError))):
                # One bounded local settlement of the exact same response.
                # No network resend, even if both persistence attempts fail.
                receipt(job_id, request_key, result=result)
            else:
                receipt(job_id, request_key, failure=failure)
        except Exception as persistence_error:
            if kind=='video_review':
                obs.event('video_review.receipt_unconfirmed',level=logging.ERROR,job_id=job_id,request_key=request_key,
                    error_type=type(persistence_error).__name__,error_code='video_review_receipt_unconfirmed',
                    error_phase='result_storage',reason='original_response_persistence_unconfirmed',
                    side_effect_state='completed' if received else failure.side_effect_state,
                    failed_attempt=2 if received else 1,retry_limit=1 if received else 0)
            else:
                report('discovery.receipt_unconfirmed',level=logging.ERROR,job_id=job_id,request_key=request_key,
                       error_type=type(persistence_error).__name__,error_code='discovery_receipt_unconfirmed',
                       error_phase='result_storage',original_error_code=failure.code,
                       side_effect_state=failure.side_effect_state, **exception_details(persistence_error))
        if isinstance(error, (Cancelled, db.LeaseLost)) or (
                kind != 'video_review' and isinstance(error, OperationError) and not received):
            raise
        raise OperationError(failure) from error
    finally:
        _request_identity.reset(identity_token)
        _request_deadline.reset(deadline_token)
