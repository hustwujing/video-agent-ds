"""One browser-equivalent direct upload for owned live cases, without URL persistence."""
import hashlib
import http.client
import re
import time
from urllib.parse import parse_qs, urlsplit

from shared.storage_budget import BOSS_PUBLIC
from user_case_journal import wall_deadline

PART = 8 * 1024 * 1024
LIMIT = 64 * 1024 * 1024
IDENTITY = re.compile('[a-f0-9]{32}')


def signed_target(url):
    if (type(url) is not str or len(url) > 8192 or not url.startswith(BOSS_PUBLIC + '/')
            or not url.isascii() or re.search(r'[\s\\#\x00-\x1f\x7f]', url)):
        raise ValueError('Invalid managed storage destination')
    target = urlsplit(url)
    if target.scheme != 'https' or target.netloc != urlsplit(BOSS_PUBLIC).netloc:
        raise ValueError('Unexpected managed storage origin')
    try:
        query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True, max_num_fields=24)
    except ValueError:
        raise ValueError('Invalid signed request') from None
    if (any(len(v) != 1 for v in query.values()) or query.get('X-Amz-Algorithm') != ['AWS4-HMAC-SHA256']
            or not re.fullmatch('[a-f0-9]{64}', query.get('X-Amz-Signature', [''])[0])):
        raise ValueError('Invalid signed request')
    return target, query


def validate_plan(plan, size):
    count = (size + PART - 1) // PART
    if (type(plan) is not dict or not isinstance(plan.get('id'), str) or not IDENTITY.fullmatch(plan['id'])
            or plan.get('part_size') != PART or type(plan.get('expires_at')) is not int
            or plan['expires_at'] <= time.time() or type(plan.get('parts')) is not list
            or len(plan['parts']) != count):
        raise ValueError('Invalid upload preparation receipt')
    identity = None
    for index, part in enumerate(plan['parts'], 1):
        if (type(part) is not dict or part.get('headers') != {} or type(part.get('part_number')) is not int
                or part['part_number'] != index or type(part.get('size')) is not int
                or part['size'] != min(PART, size - PART * (index - 1))):
            raise ValueError('Invalid upload part plan')
        target, query = signed_target(part.get('url'))
        if (not re.fullmatch(r'/[A-Za-z0-9][\w.-]{0,62}/(?:[\w-]+/)+direct/[a-f0-9]{32}', target.path)
                or query.get('partNumber') != [str(index)] or not query.get('uploadId', [''])[0]
                or query.get('X-Amz-SignedHeaders') != ['content-length;host']):
            raise ValueError('Invalid upload part binding')
        current = target.path, query['uploadId'][0]
        if identity is not None and current != identity:
            raise ValueError('Mixed multipart identity')
        identity = current
    return identity[0].rsplit('/', 1)[1] if identity else None


def exchange(url, method, data, limit):
    """Fresh TLS connection to the fixed host. No cookie jar, redirects or HTTP retries."""
    target, _ = signed_target(url)
    connection = http.client.HTTPSConnection(target.hostname, timeout=30)
    try:
        connection.request(method, target.path + '?' + target.query, body=data)
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError('Managed object HTTP ' + str(response.status))
            body = response.read(limit + 1)
            if len(body) > limit:
                raise RuntimeError('Managed object response exceeded byte bound')
            return body
    except (OSError, http.client.HTTPException, ValueError):
        raise RuntimeError('Managed object response unconfirmed, retain original identity') from None
    finally:
        connection.close()


def upload(name, data, *, control, save, remaining):
    if (type(data) is not bytes or len(data) > LIMIT or not isinstance(name, str)
            or not re.fullmatch(r'[^/\\\x00-\x1f]{1,140}', name) or name.strip().strip('.') != name):
        raise ValueError('Expected a bounded owned attachment')
    receipt = dict(name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                   phase='preparing', confirmed_parts=0)
    save(receipt)
    with wall_deadline(min(900, remaining())):
        plan = control('prepare', dict(name=name, size=len(data)))
        if isinstance(plan, dict) and isinstance(plan.get('id'), str) and IDENTITY.fullmatch(plan['id']):
            receipt.update(upload_id=plan['id'], phase='validating')
            save(receipt)
        object_id = validate_plan(plan, len(data))
        receipt.update(object_id=object_id, part_count=len(plan['parts']))
        for part in plan['parts']:
            if plan['expires_at'] <= time.time():
                raise TimeoutError('Original upload plan expired')
            i = part['part_number']
            receipt.update(phase='submitting_part', part_number=i)
            save(receipt)
            start = (i - 1) * PART
            with wall_deadline(min(130, remaining())):
                exchange(part['url'], 'PUT', data[start:start + part['size']], 4096)
            receipt.update(phase='part_received', confirmed_parts=i)
            save(receipt)
        receipt.update(phase='committing')
        save(receipt)
        saved = control('commit', dict(id=plan['id']))
        if (type(saved) is not dict or saved.get('id') != plan['id']
                or saved.get('name') != plan['id'] + '-' + name):
            raise ValueError('Original attachment commit receipt mismatch')
        receipt.update(phase='verified', asset_id=saved['id'])
        save(receipt)
        return saved['id']
