"""Read-only Bilibili search within an admitted discovery CLI process."""
import hashlib
import http.client
import ipaddress
import logging
import os
import random
import re
import time
from functools import lru_cache
from threading import Lock
from urllib.parse import quote, urlencode, urlsplit

from .http_deadline import connection_deadline
from .http_read import read_body
from .runtime_config import value

PREFIX = 'XIAOBAI_BILI_SEARCH_'
SERVICE = 'search.router.router-main'
_LOCK = Lock()


def environment():
    keys = ('ENV', 'SOURCE', 'APPKEY', 'SECRET', 'SERVICE')
    cfg = {key: os.environ.get(PREFIX + key, '') for key in keys}
    if not any(cfg.values()):
        return {}
    if cfg['ENV'] != 'pre' or cfg['SERVICE'] != SERVICE:
        raise ValueError('Bilibili search requires pre and the approved main router')
    for key in ('SOURCE', 'APPKEY', 'SECRET'):
        if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,128}', cfg[key]):
            raise ValueError('Invalid ' + PREFIX + key)
    result = {PREFIX + k: v for k, v in cfg.items()}
    for name in ('REGION', 'ZONE'):
        if not os.environ.get(name):
            raise ValueError('Bilibili search missing ' + name)
        result[name] = os.environ[name]
    result[PREFIX + 'TIMEOUT_SECONDS'] = str(value('BILI_SEARCH_TIMEOUT_SECONDS'))
    return result


def signed_path(cfg, kind, keyword, page, size):
    params = dict(appkey=cfg[PREFIX+'APPKEY'], from_source=cfg[PREFIX+'SOURCE'],
                  keyword=keyword, search_type=kind, page=page, pagesize=size,
                  ts=int(time.time()), userid=0, build=36407000, device='android',
                  main_ver='v3', mobi_app='android', platform='android', use_area=0)
    query = urlencode(sorted(params.items()), quote_via=quote)
    signature = hashlib.md5((query + cfg[PREFIX+'SECRET']).encode()).hexdigest()
    return '/main/search?' + query + '&sign=' + signature


def bvid(aid):
    # Bilibili AV/BV numbering, verified against bilibili-api-python's WTFPL transformer.
    alphabet = 'FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf'
    if not str(aid).isascii() or not str(aid).isdigit() or not 0 < int(aid) < 1 << 51:
        raise ValueError('Invalid video aid')
    number = ((1 << 51) | int(aid)) ^ 23442827791579
    chars = list('BV1000000000')
    for index in range(11, 2, -1):
        number, digit = divmod(number, 58)
        chars[index] = alphabet[digit]
    chars[3], chars[9] = chars[9], chars[3]
    chars[4], chars[7] = chars[7], chars[4]
    return ''.join(chars)


def endpoints(snapshot, service, env):
    nodes = []
    for instances in snapshot.values():
        for row in instances:
            if (row.get('env'), row.get('appid'), row.get('status')) != (env, service, 1):
                continue
            for address in row['addrs']:
                url = urlsplit(address)
                if url.scheme != 'http' or not url.port or url.username or url.path:
                    continue
                ip = ipaddress.IPv4Address(url.hostname)
                if ip in ipaddress.ip_network('10.0.0.0/8'):
                    nodes.append((str(ip), url.port))
    if not nodes:
        raise OSError('No eligible pre search node')
    return nodes


@lru_cache(maxsize=1)
def _client(env):
    from discovery import client, config, log
    log.set_log_level(logging.WARNING)
    return client.Client(config.config_from_env(deploy_env=env), request_timeout=2, fetch_retries=1)


def fetch(kind, keyword, page, size):
    cfg = environment()
    env, service = cfg[PREFIX+'ENV'], cfg[PREFIX+'SERVICE']
    deadline = time.monotonic() + int(cfg[PREFIX+'TIMEOUT_SECONDS'])
    try:
        with _LOCK:
            client = _client(env)
        host, port = random.choice(endpoints(client.fetch(service), service, env))
    except Exception as exc:
        raise DiscoveryError('Search discovery unavailable') from exc
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('Search discovery deadline')
    conn = http.client.HTTPConnection(host, port, timeout=left)
    try:
        with connection_deadline(conn, deadline) as active:
            conn.request('GET', signed_path(cfg, kind, keyword, page, size))
            active[0] = response = conn.getresponse()
            with response:
                raw = read_body(response, 2 * 1024**2, left)
                return response.status, dict(response.headers), raw, ''
    except http.client.HTTPException:
        raise OSError('Invalid search transport') from None
    finally:
        conn.close()


class DiscoveryError(OSError):
    pass
