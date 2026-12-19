"""Stream file transfers over owner-requested HTTPS links."""
from contextlib import closing, contextmanager
import http.client
import ipaddress
import os
import socket
from time import monotonic
from urllib.parse import urljoin, urlsplit

from .errors import Failure, OperationError
from .error_diagnostics import exception_details, report as diagnostic_event
from .objects import CHUNK
from .http_deadline import connection_deadline

from .runtime_config import value

TRANSFER_SECONDS = value("TRANSFER_SECONDS")


def transfer_error(code, message, retryable=False):
    return OperationError(Failure(code, message, "file_transfer", "请核对链接和文件传输权限", retryable))


def remaining(deadline):
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise TimeoutError()
    return min(value("TRANSFER_SOCKET_SECONDS"), timeout)


@contextmanager
def connection(url, deadline):
    try:
        target = urlsplit(url)
        port = target.port or 443
    except ValueError:
        raise transfer_error("invalid_transfer_url", "文件传输链接格式无效") from None
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.fragment or any(ord(c) <= 32 or ord(c) >= 127 for c in url)
            or "\\" in url or "%" in target.netloc):
        raise transfer_error("invalid_transfer_url", "请提供有效的 HTTPS 文件链接")
    host = target.hostname
    allow_private = {value.strip().lower() for value in os.getenv("XIAOBAI_TRANSFER_TRUSTED_HOSTS", "").split(",")}
    allowed = host.lower() in allow_private
    phase = 'dns'
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        if not addresses or any(
            address.is_loopback or address.is_link_local or address.is_multicast or address.is_unspecified
            or (not allowed and (not address.is_global or address.is_reserved))
            for address in (ipaddress.ip_address(value) for value in addresses)
        ):
            raise transfer_error("transfer_address_denied", "该文件链接指向未配置的网络地址")
        client = http.client.HTTPSConnection(host, port, timeout=remaining(deadline))

        def connect(_address, timeout, source_address):
            return socket.create_connection((addresses[0], port), timeout, source_address)

        client._create_connection = connect
        phase = 'exchange'
        with closing(client):
            yield client, (target.path or "/") + ("?" + target.query if target.query else "")
    except TimeoutError as error:
        diagnostic_event('transfer.failed', transport_phase=phase, error_code='transfer_timeout', **exception_details(error))
        raise transfer_error("transfer_timeout", "文件传输超时", True) from error
    except (OSError, ValueError, http.client.HTTPException) as error:
        diagnostic_event('transfer.failed', transport_phase=phase, error_code='transfer_connection_failed', **exception_details(error))
        raise transfer_error("transfer_connection_failed", "远端文件传输连接失败", True) from error


def download(url, dest, limit):
    deadline = monotonic() + TRANSFER_SECONDS
    for _ in range(value("TRANSFER_MAX_REDIRECTS") + 1):
        with connection(url, deadline) as (client, path), connection_deadline(client, deadline) as observed:
            client.request("GET", path, headers={"Accept-Encoding": "identity"})
            with client.getresponse() as response:
                observed[0] = response
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise transfer_error("transfer_source_rejected", f"远端下载返回 HTTP {response.status}")
                length = response.length
                if length is not None and length > limit:
                    raise transfer_error("transfer_too_large", "远端文件超出上传大小限制")
                size = 0
                with dest.open("wb") as out:
                    while True:
                        remaining(deadline)
                        block = response.read1(CHUNK)
                        if not block:
                            break
                        size += len(block)
                        if size > limit:
                            raise transfer_error("transfer_too_large", "远端文件超出上传大小限制")
                        out.write(block)
                if length is not None and size != length:
                    raise transfer_error("transfer_incomplete", "远端下载提前结束", True)
                return size
    raise transfer_error("transfer_redirect_limit", "文件下载链接重定向次数过多")


def upload(url, store, ref, media_type):
    deadline = monotonic() + TRANSFER_SECONDS
    size = ref["size"]
    with connection(url, deadline) as (client, path):
        store.verify_size(ref)
        client.putrequest("PUT", path, skip_accept_encoding=True)
        client.putheader("Content-Length", str(size))
        client.putheader("Content-Type", media_type)
        client.endheaders()
        if size:
            with closing(store.iter_bytes(ref, 0, size - 1)) as source:
                for block in source:
                    client.sock.settimeout(remaining(deadline))
                    client.send(block)
        with client.getresponse() as response:
            if not 200 <= response.status < 300:
                raise transfer_error("transfer_destination_rejected", f"远端上传返回 HTTP {response.status}")
    return size
