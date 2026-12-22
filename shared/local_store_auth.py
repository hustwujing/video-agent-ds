"""Additional host-only authentication for the development S3 listener."""
import os
import re
from urllib.parse import SplitResult, urlsplit

_ORIGIN = 'http://127.0.0.1:19000'
_HEADER = 'X-Xiaobai-Local-Store'


def is_local(endpoint):
    return endpoint in (_ORIGIN, _ORIGIN + '/')


def _token():
    value = os.getenv('XIAOBAI_S3_LOCAL_STORE_TOKEN', '')
    if not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('invalid local storage authentication configuration')
    return value


def headers(target: SplitResult) -> list[tuple[str, str]]:
    """Used only for default storage after signing. Never sign an artifact URL."""
    if not is_local(target.geturl()):
        return []
    return [(_HEADER, _token())]


class _Secret(bytes):
    def __repr__(self):
        return '<redacted>'


def _before_send(request, **kwargs):
    # All retries and S3 redirects are checked again, after signing and before transport.
    url = request.url
    if (not url.startswith(_ORIGIN + '/') or urlsplit(url).netloc != urlsplit(_ORIGIN).netloc
            or _HEADER in request.headers):
        raise ValueError('unexpected local storage request')
    # Botocore history retains a reference to the pre-send headers.
    request.headers = request.headers.copy()
    request.headers[_HEADER] = _Secret(_token(), 'ascii')


def configure_client(client):
    """Register only on the default local S3 client constructed with Config(proxies={})."""
    if not is_local(client.meta.endpoint_url):
        return
    if client.meta.config.proxies != {}:
        raise ValueError('local storage proxies must be disabled')
    _token()
    client.meta.events.register_last('before-send.s3', _before_send, unique_id='xiaobai-local-store')
