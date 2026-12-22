"""Bounded structural failure evidence, without exception messages or payloads."""
import hashlib
import logging
from threading import Lock
from time import monotonic
import json
import re


def report(name, **fields):
    """New diagnostic events must not replace the original failure/settlement."""
    from . import telemetry
    try:
        telemetry.event(name, **fields)
        return True
    except Exception:
        return False


def sites(error):
    frames, tb, walked = [], error.__traceback__, 0
    while tb is not None and walked < 64:
        code = tb.tb_frame.f_code
        frames.append({'file': code.co_filename.rsplit('/', 1)[-1][:120],
                       'function': code.co_name[:120], 'line': tb.tb_lineno})
        frames = frames[-8:]
        tb = tb.tb_next
        walked += 1
    return frames


def exception_details(error):
    """Keep causes, numeric diagnostics and sites; never stringify exceptions."""
    chain, seen = [], set()
    while error is not None and id(error) not in seen and len(chain) < 3:
        seen.add(id(error))
        item = {'type': type(error).__name__[:120], 'sites': sites(error)}
        if isinstance(error, json.JSONDecodeError):
            item.update(json_pos=error.pos, json_line=error.lineno, json_column=error.colno)
        if isinstance(error, OSError) and type(error.errno) is int:
            item['errno'] = error.errno
        if type(error).__module__.startswith(('pymysql.', 'MySQLdb.')) and error.args and type(error.args[0]) is int:
            item['database_code'] = error.args[0]
        if type(error).__module__ == 'sqlite3' and type(getattr(error, 'sqlite_errorcode', None)) is int:
            item['sqlite_code'] = error.sqlite_errorcode
        if type(error).__module__ == 'ssl' and type(getattr(error, 'verify_code', None)) is int:
            item['tls_verify_code'] = error.verify_code
        chain.append(item)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return {'exception_chain': chain}


# Only these bounded structural fields may cross an execution boundary.
# Never trust a child-supplied task ID, path, exception message or retry hint.
FAULT_TYPES = frozenset({
    'ValueError', 'TypeError', 'KeyError', 'IndexError', 'AssertionError', 'RuntimeError',
    'AttributeError', 'FileNotFoundError', 'FileExistsError', 'PermissionError', 'OSError',
    'IOError', 'TimeoutError', 'TimeoutExpired', 'ConnectionError', 'ConnectionResetError',
    'BrokenPipeError', 'WriteError', 'ReadError', 'ReadTimeout', 'ConnectTimeout', 'SSLError',
    'SSLEOFError', 'RemoteProtocolError', 'ClientError', 'BotoCoreError', 'EndpointConnectionError',
    'OperationalError', 'IntegrityError', 'DatabaseError', 'RedisError', 'JSONDecodeError',
    'UnicodeDecodeError', 'CalledProcessError', 'OperationError', 'ExportError', 'LeaseLost',
    'MemoryError', 'LinAlgError', 'DataError', 'Cancelled', 'MilvusException', 'SandboxException', 'ModuleNotFoundError', 'OtherError',
})
FAULT_NUMBERS = {'errno':(-65535,65535), 'database_code':(0,65535), 'http_status':(100,599),
                 'returncode':(-255,255), 'json_line':(1,2**31-1), 'json_column':(1,2**31-1)}


def boundary_detail(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('exception_type','cause_type'):
        kind = value.get(key)
        if isinstance(kind,str) and kind in FAULT_TYPES:
            result[key] = kind
    for key,(low,high) in FAULT_NUMBERS.items():
        number = value.get(key)
        if type(number) is int and low <= number <= high:
            result[key] = number
    return result


def observed_boundary(record):
    """Extract safe diagnostics from both explicit boundaries and native logs."""
    if detail := boundary_detail(record.get('boundary')):
        return detail
    fields = {'exception_type':record.get('error_type')}
    chain = record.get('exception_chain')
    if isinstance(chain, list) and 1 <= len(chain) <= 3 and all(isinstance(item,dict) for item in chain):
        if not fields['exception_type']:
            fields['exception_type'] = chain[0].get('type')
        if len(chain) > 1:
            fields['cause_type'] = chain[-1].get('type')
        for key in FAULT_NUMBERS:
            fields[key] = chain[-1].get(key, chain[0].get(key))
    return boundary_detail(fields)


def boundary_error(error):
    """Get an exception and its bounded cause without rendering arbitrary text."""
    try:
        chain = exception_details(error)['exception_chain']
        inner = chain[-1]
        fields = {**chain[0], **inner, 'exception_type':chain[0]['type']}
        if fields['exception_type'] not in FAULT_TYPES:
            fields['exception_type'] = 'OtherError'
        if len(chain)>1:
            fields['cause_type'] = inner['type']
        if type(error).__module__ == 'subprocess':
            fields['returncode'] = getattr(error, 'returncode', None)
        if type(error).__module__ == 'botocore.exceptions':
            response = getattr(error,'response',None)
            info = response.get('ResponseMetadata') if isinstance(response,dict) else None
            if isinstance(info,dict):
                fields['http_status'] = info.get('HTTPStatusCode')
        return boundary_detail(fields)
    except Exception:
        return {'exception_type':'OtherError'}


def kind(value):
    return {dict: 'object', list: 'array', str: 'string', int: 'number', float: 'number',
            bool: 'boolean', type(None): 'null'}.get(type(value), 'other')


class ResponseProbe:
    """Retain only the already bounded current payload; hash on failure, not success."""
    def __init__(self):
        self.phase = 'connect'
        self.raw = None
        self.shape = {}
        self.status = None

    def decode(self, raw):
        self.raw = raw
        self.shape = {}
        self.phase = 'json'
        try:
            result = json.loads(raw)
        except UnicodeDecodeError:
            self.phase = 'utf8'
            raise
        self.shape['root_type'] = kind(result)
        return result

    def require(self, value, expected, phase):
        self.phase = phase
        self.shape.update(actual_type=kind(value), expected_type=kind(expected()))
        if not isinstance(value, expected):
            raise ValueError('Unexpected response field type')
        return value

    def provider_error(self, value):
        self.phase = 'provider_error'
        if isinstance(value, dict):
            for key in ('code', 'type'):
                item = value.get(key)
                if type(item) is int and 0 <= item <= 2**31:
                    self.shape['upstream_error_' + key] = item
                elif isinstance(item, str) and re.fullmatch(r'[A-Za-z_0-9.-]{1,80}', item):
                    self.shape['upstream_error_' + key] = item

    def snapshot(self, error=None):
        result = {'parse_phase': self.phase, **self.shape}
        if type(self.status) is int:
            result['http_status'] = self.status
        if self.raw is not None:
            # Hash explicitly describes a bounded prefix, never the full body implicitly.
            prefix = self.raw[:65536]
            if isinstance(prefix, str):
                prefix = prefix.encode('utf-8', errors='replace')
            truncated = len(self.raw) > 65536 or len(prefix) > 65536
            prefix = prefix[:65536]
            result.update(payload_units=len(self.raw), prefix_bytes=len(prefix),
                          prefix_sha256=hashlib.sha256(prefix).hexdigest(),
                          prefix_truncated=truncated)
            stripped = prefix[:256].lstrip()
            result['body_kind'] = ('empty' if not self.raw else 'html' if stripped.startswith(b'<')
                                   else 'json_like' if stripped[:1] in (b'{', b'[') else 'other')
        if error is not None:
            result.update(exception_details(error))
        return result


INCOMPLETE_REASONS = {
    'max_output_tokens': '已达到输出额度上限',
    'content_filter': '触发内容策略',
    'missing': '上游未说明原因',
    'invalid': '上游原因格式异常',
    'other': '上游原因未识别',
}


def safe_diagnostic(value):
    """Revalidate child evidence. Identity and arbitrary keys/text cannot cross."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in ('parse_phase', 'root_type', 'actual_type', 'expected_type', 'body_kind'):
        item = value.get(key)
        if isinstance(item, str) and re.fullmatch(r'[a-z_0-9]{1,48}', item):
            out[key] = item
    reason = value.get('incomplete_reason')
    if isinstance(reason, str) and reason in INCOMPLETE_REASONS:
        out['incomplete_reason'] = reason
    for key in ('http_status', 'payload_units', 'prefix_bytes', 'max_output_tokens', 'output_tokens', 'reasoning_tokens'):
        item = value.get(key)
        if type(item) is int and 0 <= item <= 2**31:
            out[key] = item
    for key in ('upstream_error_code', 'upstream_error_type'):
        item = value.get(key)
        if type(item) is int and 0 <= item <= 2**31:
            out[key] = item
        elif isinstance(item, str) and re.fullmatch(r'[A-Za-z_0-9.-]{1,80}', item):
            out[key] = item
    digest = value.get('prefix_sha256')
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
        out['prefix_sha256'] = digest
    if type(value.get('prefix_truncated')) is bool:
        out['prefix_truncated'] = value['prefix_truncated']
    chain = value.get('exception_chain')
    if isinstance(chain, list):
        clean = []
        for item in chain[:3]:
            if not isinstance(item, dict):
                continue
            name = item.get('type')
            if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,119}', name):
                continue
            entry = {'type': name}
            for key in ('errno', 'database_code', 'sqlite_code', 'tls_verify_code', 'json_pos', 'json_line', 'json_column'):
                number = item.get(key)
                if type(number) is int and (-2**31 if key == 'errno' else 0) <= number <= 2**31:
                    entry[key] = number
            frames = item.get('sites')
            if isinstance(frames, list):
                entry['sites'] = []
                for frame in frames[:8]:
                    if not isinstance(frame, dict):
                        continue
                    location = {}
                    for key in ('file', 'function'):
                        text = frame.get(key)
                        if isinstance(text, str) and re.fullmatch(r'[A-Za-z_0-9.<>-]{1,120}', text):
                            location[key] = text
                    line = frame.get('line')
                    if type(line) is int and 0 <= line <= 10**7:
                        location['line'] = line
                    entry['sites'].append(location)
            clean.append(entry)
        out['exception_chain'] = clean
    return out


_infra_lock = Lock()
_infra_samples = {}


def infrastructure_warning(phase, error):
    """Internal constant phase names only. Never key the sampler by request or user."""
    now = monotonic()
    with _infra_lock:
        last, suppressed = _infra_samples.get(phase, (float('-inf'), 0))
        if now - last < 30:
            _infra_samples[phase] = last, suppressed + 1
            return
        _infra_samples[phase] = now, 0
    name = 'priority.cache_update_failed' if phase == 'priority_publish' else 'infrastructure.operation_failed'
    report(name, level=logging.WARNING, error_phase=phase,
           error_type=type(error).__name__, suppressed=suppressed, **exception_details(error))


def best_effort(phase, operation, *args):
    """Only for derived hints or cleanup that must preserve a primary failure."""
    try:
        operation(*args)
    except Exception as error:
        infrastructure_warning(phase, error)
