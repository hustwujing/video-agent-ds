"""Bounded read-only HTTP payload handling, including decompressed bytes."""
import gzip
import io
import time


def decode_body(raw: bytes, maximum: int) -> bytes:
    if len(raw) > maximum:
        raise ValueError('响应体积超出上限')
    if raw[:2] == b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as source:
            raw = source.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError('解压后的响应体积超出上限')
    return raw


def read_body(response, maximum: int, timeout: float) -> bytes:
    """Check wall time between socket reads; caller also sets a socket timeout.

    read1 avoids waiting for an entire chunk on a trickling HTTP response.
    The owning discovery subprocess supplies the strict whole-job deadline.
    """
    deadline = time.monotonic() + timeout
    read = getattr(response, 'read1', response.read)
    chunks = []
    total = 0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError('读取响应超过时限')
        chunk = read(min(65536, maximum - total + 1))
        if time.monotonic() >= deadline:
            raise TimeoutError('读取响应超过时限')
        if not chunk:
            break
        total += len(chunk)
        if total > maximum:
            raise ValueError('响应体积超出上限')
        chunks.append(chunk)
    return b''.join(chunks)
