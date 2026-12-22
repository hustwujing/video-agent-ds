"""Bounded partial-search evidence; never turns failed sources into an empty success."""
from contextvars import ContextVar
from functools import wraps
from http.client import HTTPException, IncompleteRead, InvalidURL
from threading import Lock
import hashlib
import json
import time
import uuid

from .errors import Failure
from .runtime_config import value
from . import failure_diagnostics, telemetry
from .reference_response import safe_response_diagnostic


_current = ContextVar('discovery_diagnostics', default=None)
MAX_WARNINGS = 16
_MESSAGES = {
    'discovery_source_unavailable': '部分检索来源未能返回可用结果',
    'discovery_image_unavailable': '部分参考图片未能下载或通过校验',
    'discovery_filter_unavailable': '图片智能筛选未完成，保留原候选顺序',
    'discovery_preview_unavailable': '参考图拼图未能生成，仍可查看单张图片',
}


class ReferenceSourceError(RuntimeError):
    """Fixed, public read-only source failure; never carries upstream text."""
    STAGES = frozenset({'bootstrap', 'nav', 'video_search', 'article_search', 'detail'})
    REASONS = frozenset({'http_non200', 'api_rejected', 'invalid_response', 'transport_error', 'missing_keys',
                         'verification_required', 'discovery_unavailable'})

    def __init__(self, stage, reason, *, status=None, api_code=None, diagnostic=None):
        if stage not in self.STAGES or reason not in self.REASONS:
            raise ValueError('Invalid reference source failure')
        if status is not None and (type(status) is not int or not 100 <= status <= 599 or status == 200):
            raise ValueError('Invalid reference HTTP status')
        if api_code is not None and (type(api_code) is not int or not -(2**31) <= api_code < 2**31 or api_code == 0):
            raise ValueError('Invalid reference API code')
        self.stage, self.reason, self.status, self.api_code = stage, reason, status, api_code
        self.data = {key: value for key, value in (('http_status', status), ('api_code', api_code)) if value is not None}
        self.diagnostic = safe_response_diagnostic(diagnostic)
        if reason == 'verification_required':
            proof = self.diagnostic
            if (stage not in ('article_search', 'video_search') or status is not None or api_code is not None
                    or proof.get('parse_phase') != 'result' or proof.get('response_status') != 200
                    or proof.get('code_type') != 'integer' or proof.get('data_type') != 'object'
                    or proof.get('result_type') != 'missing' or not proof.get('response_sha256')):
                raise ValueError('Invalid reference search challenge')
            self.public_message = 'B 站要求额外验证，部分搜索请求未能返回结果'
        elif reason == 'discovery_unavailable':
            self.public_message = 'B 站搜索服务发现失败，暂时无法获取搜索节点'
        elif api_code == -3:
            self.public_message = 'B 站搜索签名校验失败'
        elif stage == 'detail' and status == 412:
            if self.diagnostic.get('rejection') == 'bilibili_security_policy':
                self.data['rejection'] = 'bilibili_security_policy'
                self.public_message = 'B 站安全风控拒绝了视频详情请求（HTTP 412）'
            else:
                self.public_message = 'B 站拒绝了视频详情请求（HTTP 412），具体原因未确认'
        elif status == 429:
            self.public_message = '参考网站暂时限制了访问频率'
        elif status in (401, 403, 412) or reason == 'api_rejected':
            self.public_message = '参考网站暂时拒绝了访问请求'
        elif status is not None and status >= 500:
            self.public_message = '参考网站暂时无法提供服务'
        else:
            self.public_message = '暂时无法读取部分参考来源'
        super().__init__(f'{stage}:{reason};status={status};api_code={api_code}')


def _image_transport_failure(error):
    """Classify only known read-only image transport causes; never expose URL text."""
    for _ in range(3):
        if isinstance(error, HTTPException):
            if isinstance(error, InvalidURL):
                reason, message = 'invalid_url', '部分参考图片地址格式无效，已跳过'
            elif isinstance(error, IncompleteRead):
                reason, message = 'incomplete_response', '部分参考图片下载中断，未取得完整文件'
            else:
                reason, message = 'http_protocol_error', '部分图片来源返回了无效的网络响应，已跳过'
            return dict(reason=reason, message=message, stage='image_download', data={})
        if not isinstance(error, BaseException):
            break
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return {}


class _Diagnostics:
    def __init__(self):
        self.lock = Lock()
        self.records = {}
        self.count = 0
        self.search_verification_required = False
        self.detail_blocked = False

    def add(self, code, source, error):
        if code not in _MESSAGES:
            raise ValueError('Unknown discovery diagnostic code')
        # Call sites supply fixed source labels; no queries, URLs or error text.
        detail = (error.stage, error.reason, error.status, error.api_code, error.data.get('rejection')) if isinstance(error, ReferenceSourceError) else ()
        key = (code, str(source)[:48], detail)
        first = False
        with self.lock:
            self.count += 1
            if isinstance(error, ReferenceSourceError) and error.reason == 'verification_required':
                self.search_verification_required = True
            if isinstance(error, ReferenceSourceError) and error.data.get('rejection') == 'bilibili_security_policy':
                self.detail_blocked = True
            if key not in self.records and len(self.records) < MAX_WARNINGS:
                self.records[key] = {'count': 0, 'error_type': type(error).__name__[:64] if error else ''}
                if isinstance(error, ReferenceSourceError):
                    self.records[key].update(message=error.public_message, data=error.data,
                                             reason=error.reason, stage=error.stage)
                elif code == 'discovery_image_unavailable':
                    self.records[key].update(_image_transport_failure(error))
                first = True
            if key in self.records:
                self.records[key]['count'] += 1
        if first and error is not None:
            evidence = _evidence(error, code, key[1])
            with self.lock:
                self.records[key].update(evidence)

    def snapshot(self):
        with self.lock:
            return self.count, [(code, source, dict(value)) for (code, source, _), value in self.records.items()]


def optional_detail_blocked():
    if not value("BILI_SEARCH_DETAIL_ENABLED"):
        return True
    current = _current.get()
    if current is None:
        return False
    with current.lock:
        return current.detail_blocked


def bilibili_search_blocked():
    # Only subsequent lookups sharing this request. No cross-user cache or retry.
    current = _current.get()
    if current is None:
        return False
    with current.lock:
        return current.search_verification_required


def record(code, source, error=None):
    current = _current.get()
    if current is not None:
        current.add(code, source, error)


def _evidence(error, code, source):
    reference = uuid.uuid4().hex
    result = {'reference':reference}
    try:
        context = {key:str(value)[:128] for key, value in telemetry.context.get().items()
                   if key in ('trace_id', 'conversation_id', 'job_id', 'turn_id')}
        row = {'ts':time.time(), **context, 'reference':reference, 'code':code, 'source':source,
               'exceptions':failure_diagnostics.exception_chain(error)}
        if isinstance(error, ReferenceSourceError):
            row['response_diagnostic'] = error.diagnostic
        raw = (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
        if len(raw) > failure_diagnostics.MAX_RECORD_BYTES:
            raise ValueError('Discovery diagnostic exceeds byte bound')
        failure_diagnostics._append(raw, name='discovery-failures.jsonl')
        result.update(evidence_saved=True, evidence_sha256=hashlib.sha256(raw).hexdigest())
    except Exception as failure:
        result.update(evidence_saved=False, evidence_error_type=type(failure).__name__)
    return result


def _notice(result, records):
    # A blocked search route can coexist with candidates from another lookup.
    reason = next((d['message'] for _, _, d in records if d.get('reason') == 'verification_required'), '')
    reason = reason or next((d['message'] for _, _, d in records if d.get('data', {}).get('rejection')), '')
    reason = reason or next((d['message'] for _, _, d in records if d.get('message')), '')
    if result.get('video_candidates'):
        prefix = (reason or '部分检索或素材处理未完成') + '。现有结果可能不完整，你可以从已返回的视频中选择参考。'
    elif result.get('images') or result.get('preview_images'):
        prefix = (reason or '部分检索或素材处理未完成') + '。现有结果可能不完整，仍可查看已返回的参考图。'
    elif reason:
        prefix = reason + '。部分参考来源暂时无法访问，不能据此判断没有匹配结果。'
    else:
        prefix = '部分检索或素材处理未完成，现有结果可能不完整。'
    return prefix + '你可以提供参考链接、上传素材，或补充作品名和版本。'


def observe(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        existing = _current.get()
        diagnostics = existing if existing is not None else _Diagnostics()
        token = _current.set(diagnostics)
        try:
            result = fn(*args, **kwargs)
            count, records = diagnostics.snapshot()
            result['partial_result'] = bool(count)
            result['warning_count'] = count
            result['warnings'] = [dict(
                Failure(code, detail.get('message') or _MESSAGES[code], 'reference_research',
                        '可继续选择已返回的候选；需要补充时由用户决定新的检索或上传').public(),
                reference=detail.get('reference') or telemetry.context.get().get('trace_id'),
                source=source, count=detail['count'], **({'data': detail['data'], 'reason': detail['reason'],
                    'stage': detail['stage']} if 'data' in detail else {})) for code, source, detail in records]
            if count:
                if result.get('status') in {'no_image_found', 'no_reliable_result'}:
                    result['status'] = 'search_incomplete'
                result['user_message'] = _notice(result, records)
                result['next_action_rule'] = (
                    '先向用户说明 user_message 中未完成的部分和原因；不能断言不存在相关素材，也不要自动重复模型请求。'
                    '没有可用候选时使用文字澄清，允许补充信息或上传素材；不要伪造参考或自动推进创作。'
                    + result.get('next_action_rule', ''))
            return result
        finally:
            _current.reset(token)
            if existing is None:
                count, records = diagnostics.snapshot()
                if count:
                    telemetry.event('discovery.partial_result', warning_count=count,
                                    warnings=[dict(code=c, source=s, **d) for c, s, d in records])
    return call
