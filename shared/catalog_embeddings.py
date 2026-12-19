"""Optional catalog vectors. SQL admits each profile/input once, before sending."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import struct
import time
from urllib.parse import urlsplit

from .http_deadline import connection_deadline
from .runtime_config import value


@dataclass(frozen=True)
class Profile:
    endpoint: str
    model: str
    dimensions: int
    key_file: Path

    @property
    def identity(self):
        return digest([self.endpoint, self.model, self.dimensions])


def digest(fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def credential(path):
    if not path.is_file() or path.stat().st_size > 8192:
        raise ValueError('Invalid material embedding credential file')
    with path.open('rb') as stream:
        key = stream.read(8193).strip()
    if not re.fullmatch(rb'[!-~]{1,8192}', key):
        raise ValueError('Invalid material embedding credential')
    return key.decode('ascii')


def profile():
    if not value('LIBRARY_EMBEDDING_MAX_INPUTS'):
        return None
    endpoint = os.getenv('XIAOBAI_LIBRARY_EMBEDDING_URL', '')
    model = os.getenv('XIAOBAI_LIBRARY_EMBEDDING_MODEL', '')
    path = Path(os.getenv('XIAOBAI_LIBRARY_EMBEDDING_KEY_FILE', ''))
    url = urlsplit(endpoint)
    local = url.scheme == 'http' and url.hostname in ('127.0.0.1', '::1')
    if (not (local or url.scheme == 'https') or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or not url.path.endswith('/embeddings')
            or not re.fullmatch(r'[!-~]{1,512}', endpoint) or url.port == 0
            or not re.fullmatch(r'[a-zA-Z0-9_.:/-]{1,160}', model) or not path.is_absolute()):
        raise ValueError('Invalid material embedding endpoint, model or credential path')
    credential(path)
    return Profile(endpoint, model, value('LIBRARY_EMBEDDING_DIMENSIONS'), path)


def document_text(doc):
    parts = [str(doc.get('title') or ''), ' '.join(map(str, (doc.get('aliases') or [])[:8])),
             ' '.join(map(str, (doc.get('trigger_scenarios') or [])[:4])), str(doc.get('summary') or ''),
             ' '.join(map(str, (doc.get('tags') or [])[:10]))]
    return ' | '.join(part.strip() for part in parts if part.strip())[:800]


def _read(cur, keys, *, current=False):
    placeholders = ','.join(['%s'] * len(keys))
    cur.execute('SELECT input_hash,CASE WHEN is_deleted=0 AND state=\'completed\' THEN vector_bytes END AS result '
                'FROM material_embedding_inputs WHERE input_hash IN (' + placeholders + ') LIMIT 64'
                + (' FOR UPDATE' if current else ''), tuple(keys))
    return {row['input_hash']: row['result'] for row in cur.fetchall()}


def _reserve(profile_id, purpose, inputs):
    from . import db
    with db.tx() as cur:
        known = _read(cur, inputs)
        if len(known) == len(inputs):
            return known, [], None
        cur.execute("SELECT charged FROM material_embedding_budget WHERE scope_key='global' AND is_deleted=0")
        current = cur.fetchone()
        if current and current['charged'] >= value('LIBRARY_EMBEDDING_MAX_INPUTS'):
            return known, [], None
    with db.tx() as cur:
        cur.execute("INSERT INTO material_embedding_budget(scope_key,charged) VALUES('global',0) "
                    "ON DUPLICATE KEY UPDATE scope_key='global'")
        cur.execute("SELECT charged FROM material_embedding_budget WHERE scope_key='global' AND is_deleted=0 FOR UPDATE")
        row = cur.fetchone()
        if not row:
            raise RuntimeError('Missing material embedding budget')
        known = _read(cur, inputs, current=True)
        remaining = max(0, value('LIBRARY_EMBEDDING_MAX_INPUTS') - row['charged'])
        todo = [key for key in inputs if key not in known][:remaining]
        if not todo:
            return known, [], None
        request = db.ident()
        cur.execute("UPDATE material_embedding_budget SET charged=charged+%s WHERE scope_key='global' AND is_deleted=0",
                    (len(todo),))
        cur.executemany("INSERT INTO material_embedding_inputs(input_hash,profile_hash,purpose,request_id,"
                        "item_position,state) VALUES(%s,%s,%s,%s,%s,'unknown')",
                        [(key, profile_id, purpose, request, i) for i,key in enumerate(todo)])
    return known, todo, request


def _decode(data, count, width):
    if not isinstance(data, list) or len(data) != count:
        raise ValueError('Invalid embedding result count')
    result = {}
    for item in data:
        index = item.get('index') if isinstance(item,dict) else None
        if type(index) is not int or not 0 <= index < count or index in result:
            raise ValueError('Invalid embedding index')
        vector = item.get('embedding')
        if (not isinstance(vector,list) or len(vector) != width or
                any(type(x) not in (int,float) or not math.isfinite(x) for x in vector)):
            raise ValueError('Invalid embedding dimensions or value')
        scale = math.hypot(*vector)
        if scale <= 1e-8 or not math.isfinite(scale):
            raise ValueError('Invalid embedding norm')
        result[index] = struct.pack('<%df' % width, *(x / scale for x in vector))
    return [result[i] for i in range(count)]


def _send(config, texts, request, deadline):
    status = provider = None
    state, code, result = 'unknown', 'embedding_transport', None
    try:
        url = urlsplit(config.endpoint)
        connection = http.client.HTTPSConnection if url.scheme == 'https' else http.client.HTTPConnection
        headers = {'Authorization':'Bearer ' + credential(config.key_file), 'Content-Type':'application/json',
                   'Idempotency-Key':request}
        body = json.dumps({'model':config.model,'input':texts},ensure_ascii=False).encode()
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        with closing(connection(url.hostname,url.port,timeout=remaining)) as client, connection_deadline(client,deadline) as seen:
            client.connect()
            if time.monotonic() >= deadline:
                raise TimeoutError()
            client.request('POST',url.path,body,headers)
            response = seen[0] = client.getresponse()
            status = response.status
            original = response.getheader('x-request-id','')
            provider = original if re.fullmatch(r'[A-Za-z0-9_.:/-]{1,160}', original) else None
            if status != 200:
                return state, status, provider, 'embedding_http_status', None
            limit = min(8*1024**2, 4096 + len(texts)*(config.dimensions*40+512))
            raw = response.read(limit+1)
            if len(raw)>limit:
                return state, status, provider, 'embedding_response_limit', None
        code = 'embedding_invalid_response'
        payload = json.loads(raw)
        if isinstance(payload,dict) and isinstance(payload.get('data'),list) and not payload.get('error'):
            state = 'completed'
            if payload.get('model',config.model) == config.model:
                result = _decode(payload['data'],len(texts),config.dimensions)
                code = None
    except TimeoutError:
        code = 'embedding_timeout'
    except (ValueError,OverflowError,RecursionError,OSError,http.client.HTTPException):
        pass
    return state,status,provider,code,result


def vectors(config, purpose, texts, deadline):
    from . import db, telemetry
    if purpose not in ('query','document') or not 1 <= len(texts) <= 64:
        raise ValueError('Invalid embedding batch')
    if purpose == 'query' and len(texts) != 1:
        raise ValueError('Only one query is allowed per embedding request')
    maximum = 1000 if purpose == 'query' else 800
    if any(not isinstance(t,str) or len(t)>maximum for t in texts):
        raise ValueError('Invalid embedding input')
    profile_id = config.identity
    keys = [digest([profile_id,purpose,t]) for t in texts]
    inputs = {key:text for key,text in zip(keys,texts) if text.strip()}
    if not inputs or time.monotonic() >= deadline:
        return [None]*len(texts)
    known,todo,request = _reserve(profile_id,purpose,inputs)
    if todo:
        state,status,provider,code,results = _send(config,[inputs[k] for k in todo],request,
            min(deadline,time.monotonic()+value('LIBRARY_EMBEDDING_TIMEOUT_SECONDS')))
        with db.tx() as cur:
            packed = results or [None]*len(todo)
            values = ','.join(['%s']*len(todo))
            cur.execute("UPDATE material_embedding_inputs SET state=%s,http_status=%s,provider_id=%s,"
                        "error_code=%s,vector_bytes=ELT(item_position+1," + values + ") "
                        "WHERE request_id=%s AND item_position>=0 AND item_position<%s "
                        "AND is_deleted=0 AND state='unknown' AND error_code IS NULL",
                        (state,status,provider,code,*packed,request,len(todo)))
            if cur.rowcount != len(todo):
                raise RuntimeError('Embedding receipt lost original request identity')
            known.update(zip(todo,packed))
        telemetry.event('catalog.embedding.receipt',request_id=request,purpose=purpose,input_count=len(todo),
                        http_status=status,side_effect_state=state,error_code=code,
                        error_phase='embedding' if code else None,
                        reason=code,result_count=len(results) if results else 0)
    return [list(struct.unpack('<%df' % config.dimensions, known[k])) if known.get(k) else None for k in keys]
