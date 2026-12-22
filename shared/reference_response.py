"""Bounded response diagnostics shared by the read-only CLI and host log boundary.

Only fixed labels, types, byte counts and a digest leave the parser. Never retain
headers, URLs, response text, arbitrary JSON keys or exception arguments.
"""
import hashlib
import json

from .http_read import decode_body


_TYPES = frozenset({'missing', 'null', 'object', 'array', 'string', 'integer', 'number', 'boolean', 'other'})
_PHASES = frozenset({'transport', 'decompress', 'utf8', 'json', 'root', 'api_code',
                     'result', 'bootstrap_data', 'bootstrap_id', 'nav_data', 'nav_keys'})
_ERRORS = frozenset({'OSError', 'TimeoutError', 'HTTPError', 'URLError', 'ConnectionError',
                     'ConnectionResetError', 'BrokenPipeError', 'BadGzipFile', 'EOFError',
                     'UnicodeDecodeError', 'JSONDecodeError', 'ValueError', 'KeyError',
                     'TypeError', 'AttributeError', 'RecursionError', 'error', 'other'})
_FIELDS = ('root', 'code', 'data', 'result', 'wbi_img', 'img_url', 'sub_url', 'b_3')
_MIME = frozenset({'application/json', 'text/json', 'text/html', 'text/plain',
                   'application/octet-stream', 'missing', 'other'})
_NUMBERS = {'response_status': (100, 599), 'response_bytes': (0, 2 * 1024**2),
            'decoded_bytes': (0, 4 * 1024**2), 'json_position': (0, 4 * 1024**2),
            'json_line': (1, 4 * 1024**2 + 1), 'json_column': (1, 4 * 1024**2 + 1)}


def safe_response_diagnostic(value):
    """Revalidate untrusted child fields without traversing arbitrary structures."""
    if not isinstance(value, dict):
        return {}
    output = {}
    labels = {'parse_phase': _PHASES, 'exception_type': _ERRORS, 'content_type': _MIME,
              'body_kind': frozenset({'empty', 'html', 'json_like', 'other'}),
              **{field + '_type': _TYPES for field in _FIELDS}}
    for key, allowed in labels.items():
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            output[key] = item
    for key, (low, high) in _NUMBERS.items():
        item = value.get(key)
        if type(item) is int and low <= item <= high:
            output[key] = item
    digest = value.get('response_sha256')
    if isinstance(digest, str) and len(digest) == 64 and all(c in '0123456789abcdef' for c in digest):
        output['response_sha256'] = digest
    if (value.get('rejection') == 'bilibili_security_policy' and output.get('response_status') == 412
            and output.get('content_type') == 'text/html' and output.get('response_sha256')
            and 0 < output.get('response_bytes', 0) <= 65536):
        output['rejection'] = 'bilibili_security_policy'
    return output


def _type(value):
    return {dict: 'object', list: 'array', str: 'string', int: 'integer', float: 'number',
            bool: 'boolean', type(None): 'null'}.get(type(value), 'other')


class ResponseDiagnostic:
    def __init__(self):
        self.fields = {'parse_phase': 'transport'}

    def phase(self, phase):
        self.fields['parse_phase'] = phase

    def received(self, status, headers, raw):
        self.fields.update(response_status=status, response_bytes=len(raw),
                           response_sha256=hashlib.sha256(raw).hexdigest())
        mime = 'missing'
        # Native HTTP headers are bounded by the HTTP reader; limit inspection too.
        for index, (key, value) in enumerate(headers.items()):
            if index >= 64:
                break
            if str(key).lower() == 'content-type':
                mime = str(value)[:128].split(';', 1)[0].strip().lower()
                break
        self.fields['content_type'] = mime if mime in _MIME else 'other'
        self._kind(raw)

    def _kind(self, raw):
        prefix = raw[:256].lstrip().lower()
        self.fields['body_kind'] = ('empty' if not raw else
            'html' if prefix.startswith((b'<!doctype html', b'<html')) else
            'json_like' if prefix.startswith((b'{', b'[')) else 'other')

    def decode(self, raw):
        self.phase('decompress')
        decoded = decode_body(raw, 4 * 1024**2)
        self.fields['decoded_bytes'] = len(decoded)
        self._kind(decoded)
        self.phase('utf8')
        text = decoded.decode('utf-8')
        self.phase('json')
        value = json.loads(text)
        self.phase('root')
        self.fields['root_type'] = _type(value)
        # Fixed paths only; never enumerate response keys or copy values.
        for field in ('code', 'data'):
            self.fields[field + '_type'] = _type(value[field]) if isinstance(value, dict) and field in value else 'missing'
        data = value.get('data') if isinstance(value, dict) else None
        for field in ('result', 'wbi_img', 'b_3'):
            self.fields[field + '_type'] = _type(data[field]) if isinstance(data, dict) and field in data else 'missing'
        wbi = data.get('wbi_img') if isinstance(data, dict) else None
        for field in ('img_url', 'sub_url'):
            self.fields[field + '_type'] = _type(wbi[field]) if isinstance(wbi, dict) and field in wbi else 'missing'
        return value

    def snapshot(self, error=None):
        fields = dict(self.fields)
        if error is not None:
            name = type(error).__name__
            fields['exception_type'] = name if name in _ERRORS else 'other'
            if isinstance(error, json.JSONDecodeError):
                fields.update(json_position=error.pos, json_line=error.lineno, json_column=error.colno)
        return safe_response_diagnostic(fields)


def detail_response(status, headers, raw):
    """Only the known Bilibili detail error template confirms a policy block."""
    diagnostic = ResponseDiagnostic()
    diagnostic.received(status, headers, raw)
    fields = diagnostic.snapshot()
    if (status == 412 and fields.get('content_type') == 'text/html' and len(raw) <= 65536
            and b'class="txt-item err-default"' in raw
            and ('由于触发哔哩哔哩安全风控策略，该次访问请求被拒绝'.encode() in raw
                 or b'The request was rejected because of the bilibili security control policy.' in raw)):
        fields['rejection'] = 'bilibili_security_policy'
    return fields
