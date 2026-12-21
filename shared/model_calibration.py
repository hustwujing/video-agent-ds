"""Bounded, process-local estimates. No prompt or credential survives a request."""
import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import blake2b
import json
import os
import secrets
import struct
from time import monotonic


def dimensions(data, mime):
    if mime == 'image/png' and data.startswith(b'\x89PNG\r\n\x1a\n') and data[12:16] == b'IHDR':
        return struct.unpack('>II', data[16:24])
    if mime == 'image/gif' and data[:6] in (b'GIF87a', b'GIF89a'):
        return struct.unpack('<HH', data[6:10])
    if mime == 'image/webp' and data.startswith(b'RIFF') and data[8:16] == b'WEBPVP8X' and len(data) >= 30:
        return tuple(int.from_bytes(data[i:i+3], 'little') + 1 for i in (24, 27))
    if mime in ('image/jpeg', 'image/jpg') and data.startswith(b'\xff\xd8'):
        offset = 2
        for _ in range(256):
            if offset + 9 > len(data) or data[offset] != 255:
                break
            marker, length = struct.unpack_from('>BH', data, offset + 1)
            if length < 2 or offset + 2 + length > len(data):
                break
            if marker in (192, 193, 194, 195) and length >= 7:
                height, width = struct.unpack_from('>HH', data, offset + 5)
                return width, height
            offset += 2 + length
    raise ValueError('unsupported_image')


def image_discount(item):
    """Only known media blocks qualify. Never discount ordinary text containing data URIs."""
    if not isinstance(item, dict) or not isinstance(item.get('content'), list):
        return 0
    discount = 0
    for block in item['content']:
        if not isinstance(block, dict):
            continue
        kind = block.get('type')
        if kind == 'image' and isinstance(block.get('source'), dict) and block['source'].get('type') == 'base64':
            mime, encoded = block['source']['media_type'], block['source']['data']
        elif kind in ('input_image', 'image_url'):
            url = block.get('image_url')
            if isinstance(url, dict):
                url = url.get('url')
            if not isinstance(url, str) or not url.startswith('data:image/'):
                continue
            mime, encoded = url[5:].split(';base64,', 1)
        else:
            continue
        width, height = dimensions(base64.b64decode(encoded, validate=True), mime)
        if not (0 < width <= 8192 and 0 < height <= 8192):
            raise ValueError('image_dimensions')
        tiles = ((width + 511) // 512) * ((height + 511) // 512)
        discount += max(0, len(encoded) // 2 - max(2048, tiles * 1024))
    return discount


@dataclass(frozen=True, slots=True)
class Estimate:
    scope: bytes
    digest: bytes
    count: int
    legacy: int
    full: int
    candidate: int
    matched: bool
    applied: bool
    started: float

    def metrics(self):
        return dict(full_input_estimate=self.legacy, image_adjusted_estimate=self.full,
                    calibrated_input_estimate=self.candidate, prefix_matched=self.matched,
                    calibration_applied=self.applied)


class Calibration:
    """Mutation is event-loop only. Worker threads compute immutable candidates."""
    def __init__(self, capacity=4096, ttl=900):
        self.entries = OrderedDict()
        self.capacity, self.ttl = capacity, ttl
        self.secret = secrets.token_bytes(32)
        self.busy = 0

    def digest(self, value):
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
        return blake2b(raw, key=self.secret, digest_size=32).digest()

    def compute(self, key, started, prior, payload, field, legacy, enabled):
        history = payload[field]
        digest = self.digest([field, {k: v for k, v in payload.items() if k != field}])
        discount = 0
        appended = 0
        baseline = None
        for index, item in enumerate(history, 1):
            adjusted = image_discount(item)
            discount += adjusted
            raw = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
            if baseline:
                # A client can reserialize old entries with less whitespace.
                appended += max(0, (len(raw) + 1) // 2 - adjusted)
            part = blake2b(raw, key=self.secret, digest_size=32).digest()
            digest = blake2b(digest + part, digest_size=32).digest()
            del raw
            if prior and index == prior[0].count and index < len(history) and digest == prior[0].digest:
                baseline = prior[1]
        full = max(1, legacy - discount)
        matched = bool(baseline and full >= prior[0].full)
        candidate = full
        if matched:
            candidate = min(full, (baseline * 105 + 99) // 100 + 512 + max(appended, full - prior[0].full))
        return Estimate(key, digest, len(history), legacy, full, candidate, matched,
                        enabled and candidate < legacy, started)

    async def begin(self, scope, payload, size, route):
        mode = os.getenv('XIAOBAI_GATEWAY_INPUT_CALIBRATION', 'shadow')
        if mode == 'off':
            return None
        key = self.digest(scope)
        now = monotonic()
        while self.entries and now - next(iter(self.entries.values()))[0].started >= self.ttl:
            self.entries.popitem(last=False)
        prior = self.entries.pop(key, None)
        field = 'input' if 'input' in payload else 'messages'
        history = payload.get(field)
        if (not isinstance(history, list) or not 0 < len(history) <= 4096 or size > 16 * 1024**2
                or 'previous_response_id' in payload or 'conversation' in payload or self.busy >= 2):
            return None
        enabled = mode == 'apply' and route in os.getenv('XIAOBAI_GATEWAY_CALIBRATED_ROUTES', '').split(',')
        marker = Estimate(key, b'', 0, 0, 0, 0, False, False, now)
        self.entries[key] = (marker, None)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)
        self.busy += 1
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, self.compute, key, now, prior, payload, field, size // 2, enabled)
        except RuntimeError:
            self.busy -= 1
            return None
        future.add_done_callback(self.release)
        try:
            result = await asyncio.shield(future)
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError, struct.error):
            return None
        if self.entries.get(key, (None,))[0] is not marker:
            return None
        self.entries[key] = (result, None)
        return result

    def release(self, future):
        self.busy -= 1
        if not future.cancelled():
            future.exception()

    def finish(self, ticket, actual):
        entry = self.entries.get(ticket.scope)
        if entry and entry[0] is ticket and entry[1] is None:
            if type(actual) is int and 0 < actual <= 64 * 1024**2:
                self.entries[ticket.scope] = (ticket, actual)
            else:
                self.entries.pop(ticket.scope)
