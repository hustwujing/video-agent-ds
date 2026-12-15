"""Public read failures distinguish coordination from unavailable dependencies."""
from fastapi import HTTPException
from redis.exceptions import AuthenticationError, ConnectionError, TimeoutError

from shared import telemetry as obs
from shared.errors import Failure, exception_site, safe_reason
from shared.runtime_config import value


def unavailable(error, *, session=False, reason=None, conversation_id=None):
    subject = '登录状态' if session else '任务进度'
    prefix = 'session_state' if session else 'state_cache'
    if reason == 'cursor_behind':
        code, message = 'state_cursor_behind', '任务进度版本暂未追平，已有内容已保留'
    elif isinstance(error, AuthenticationError):
        code, message = prefix+'_auth_failed', subject+'服务认证失败'
    elif isinstance(error, TimeoutError):
        code, message = prefix+'_timeout', '读取'+subject+'超时'
    elif isinstance(error, ConnectionError):
        code, message = prefix+'_unavailable', '暂时无法连接'+subject+'服务'
    else:
        code, message = prefix+'_read_failed', subject+'读取失败'
    failure = Failure(code, message, 'authorization' if session else 'state_read',
                      '正在自动重试；请保留当前内容，持续出现时提供排查编号', True)
    obs.event('state.read.unavailable', conversation_id=conversation_id, error_code=code,
              error_type=type(error).__name__, error_phase=failure.phase,
              reason=reason or safe_reason(str(error)), error_site=exception_site(error))
    return HTTPException(503, failure, headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS')),
                                               'Cache-Control':'no-store'})
