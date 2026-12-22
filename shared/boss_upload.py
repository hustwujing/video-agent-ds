"""Conversation uploads via BOSS multipart, called in a bounded pool outside SQL.

The API generates a fresh random object_id, persists the returned ticket, and
rechecks owner, conversation and expiry before each operation. Never accept a
client key, upload ID or part manifest. A part URL is the only public capability.
On ambiguous completion, recover the original object by HEAD before any retry.
Abort touches only an unfinished multipart session. Configure storage lifecycle
cleanup for abandoned uploads (including lost create replies) and orphan objects.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import os
import re
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import ClientError

from .error_diagnostics import exception_details, report
from .errors import Failure, OperationError
from .objects import ObjectStore, boss_public_origin
from .runtime_config import value
from .storage_budget import BOSS_ORIGIN


PART_BYTES = 8 * 1024**2
_FIELDS = {'storage','prefix','object_id','size','media_type','target','upload_id'}
_ETAG = re.compile(r'"[A-Za-z0-9._-]{1,128}"|[A-Za-z0-9._-]{1,128}')
_MIME = re.compile(r'[0-9A-Za-z!#$&^_.+-]+/[0-9A-Za-z!#$&^_.+-]+')


def _require(condition):
    if not condition:
        raise OperationError(Failure('uploaded_object_mismatch','上传文件或分片与签发记录不一致',
                                     'storage_read','核对原文件并继续上传缺失的分片'))


def _error(stage, error):
    data = error.response if isinstance(error,ClientError) else {}
    code = str(data.get('Error',{}).get('Code',''))
    status = data.get('ResponseMetadata',{}).get('HTTPStatusCode')
    report('object.multipart_failed', upload_stage=stage, error_type=type(error).__name__,
           storage_code=code if re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', code) else None,
           http_status=status if type(status) is int else None, **exception_details(error))


@contextmanager
def _store(stage):
    try:
        with ExitStack() as stack:
            store = ObjectStore('bos',retry_attempts=0)
            stack.callback(store.client.close)
            stack.callback(store.public_client.close)
            if (store.public_client.meta.config.signature_version != 's3v4'
                    or store.client.meta.config.signature_version != 's3v4'
                    or store.public_client.meta.endpoint_url.rstrip('/') != boss_public_origin()):
                raise ValueError('BOSS requires SigV4 and the configured public origin')
            yield store
    except OperationError:
        raise
    except Exception as error:
        _error(stage,error)
        read = stage in ('status','presign')
        phase = 'storage_read' if read else 'storage_write'
        raise OperationError(Failure(phase+'_failed','文件服务暂时无法确认上传状态',phase,
                                     '保留原文件，稍后核对原上传状态',stage!='begin',
                                     'none' if read else 'unknown')) from None


def _base(store, object_id, size, media_type):
    prefix = store.prefix or 'attachments'
    _require(type(object_id) is str and re.fullmatch('[0-9a-f]{32}',object_id)
             and type(size) is int and 0 <= size <= value('MAX_UPLOAD_BYTES')
             and type(media_type) is str and len(media_type)<=96 and _MIME.fullmatch(media_type))
    if not (len(prefix)<=512 and re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*',prefix)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,62}', store.bucket)):
        raise ValueError('invalid attachment storage configuration')
    public = boss_public_origin()
    endpoint = store.client.meta.endpoint_url.rstrip('/')
    if (not re.fullmatch(r'https://[A-Za-z0-9.-]{1,253}(?::[1-9][0-9]{0,4})?', public)
            or endpoint != BOSS_ORIGIN
            or endpoint != os.environ['XIAOBAI_BOS_ENDPOINT'].rstrip('/')):
        raise ValueError('invalid attachment storage origin')
    scope = '\n'.join([store.bucket, endpoint, public, store.client.meta.region_name])
    return {'storage':'bos','prefix':prefix,'object_id':object_id,'size':size,'media_type':media_type,
            'target':hashlib.sha256(scope.encode()).hexdigest()}


def _key(store, ticket):
    return {'Bucket':store.bucket, 'Key':ObjectStore.key(ticket)}


def _identity(result, params):
    for key, expected in params.items():
        if key in result:
            _require(result[key]==expected)


def _upload_id(raw):
    _require(type(raw) is str and re.fullmatch('[!-~]{1,1024}',raw))
    return raw


def _session(store, ticket):
    _require(type(ticket) is dict and set(ticket)==_FIELDS)
    expected = _base(store,ticket['object_id'],ticket['size'],ticket['media_type'])
    _require(all(ticket[key]==val for key,val in expected.items()))
    params = _key(store,ticket)
    if ticket['size']:
        params['UploadId'] = _upload_id(ticket['upload_id'])
    else:
        _require(ticket['upload_id']=='')
    return params


def begin(object_id, size, media_type):
    """Call exactly once per fresh server-generated object identity."""
    with _store('begin') as store:
        ticket = _base(store,object_id,size,media_type)
        params = _key(store,ticket)
        if size:
            result = store.client.create_multipart_upload(**params,ContentType=media_type)
            _identity(result,params)
            ticket['upload_id'] = _upload_id(result.get('UploadId'))
        else:
            # BOSS does not accept an empty UploadPart. No user bytes are relayed.
            store.client.put_object(**params, ContentType=media_type, ContentLength=0, Body=b'')
            ticket['upload_id'] = ''
        return ticket


def _count(size):
    return (size + PART_BYTES - 1)//PART_BYTES


def _amount(size, part):
    _require(type(part) is int and 1 <= part <= _count(size))
    return min(PART_BYTES, size-(part-1)*PART_BYTES)


def _presign(store, params, ticket, part_number, ttl):
    amount = _amount(ticket['size'],part_number)
    _require(type(ttl) is int and 1 <= ttl <= 604800)
    url = store.public_client.generate_presigned_url(
        'upload_part', Params={**params,'PartNumber':part_number,'ContentLength':amount},
        ExpiresIn=ttl, HttpMethod='PUT')
    target = urlsplit(url)
    query = parse_qs(target.query,strict_parsing=True,max_num_fields=16)
    if not (len(url)<=8192 and 'https://'+target.netloc==boss_public_origin() and target.scheme=='https'
            and not target.fragment and target.path=='/'+params['Bucket']+'/'+params['Key']
            and query.get('partNumber')==[str(part_number)] and query.get('uploadId')==[params['UploadId']]
            and query.get('X-Amz-Expires')==[str(ttl)]
            and query.get('X-Amz-SignedHeaders')==['content-length;host']
            and query.get('X-Amz-Algorithm')==['AWS4-HMAC-SHA256']
            and len(query.get('X-Amz-Signature',[]))==1):
        raise ValueError('invalid presigned multipart request')
    return {'url':url,'headers':{},'part_number':part_number,'size':amount}


def presign(ticket, part_number, *, ttl):
    """Authorize one browser PUT of the exact part length, up to ticket expiry."""
    with _store('presign') as store:
        return _presign(store,_session(store,ticket),ticket,part_number,ttl)


def presign_all(ticket, *, ttl) -> list[dict]:
    """Use one client pair for all at most 640 parts. No storage requests."""
    with _store('presign') as store:
        params = _session(store,ticket)
        return [_presign(store,params,ticket,number,ttl) for number in range(1,_count(ticket['size'])+1)]


def _etag(tag):
    _require(type(tag) is str and _ETAG.fullmatch(tag))
    return tag


def _head(store, ticket):
    try:
        result = store.client.head_object(**_key(store,ticket))
    except ClientError as error:
        if error.response.get('Error',{}).get('Code') in ('NoSuchKey','404','NotFound'):
            return None
        raise
    _require(type(result.get('ContentLength')) is int and result['ContentLength']==ticket['size']
             and result.get('ContentType')==ticket['media_type'])
    ref = {key:ticket[key] for key in ('storage','prefix','object_id','size')}
    return {**ref,'etag':_etag(result.get('ETag'))}


def _parts(store, ticket, params):
    # MAX_UPLOAD_BYTES <= 5 GiB, so even the largest ticket has only 640 parts.
    count = _count(ticket['size'])
    result = store.client.list_parts(**params, MaxParts=count+1)
    _identity(result,params)
    rows = result.get('Parts',[])
    _require(result.get('IsTruncated',False) is False and type(rows) is list and len(rows)<=count)
    valid = {}
    seen = set()
    for row in rows:
        number = row.get('PartNumber')
        size = _amount(ticket['size'],number)
        _require(number not in seen and type(row.get('Size')) is int)
        seen.add(number)
        if row['Size']==size:
            valid[number] = _etag(row.get('ETag'))
    return valid


def status(ticket) -> list[int]:
    """Only full-length uploaded parts may be skipped on resume."""
    with _store('status') as store:
        params = _session(store,ticket)
        if not ticket['size']:
            return []
        if _head(store,ticket):
            return list(range(1,_count(ticket['size'])+1))
        return sorted(_parts(store,ticket,params))


def complete(ticket, media_type):
    """Publish only after HEAD. A lost CompleteMultipartUpload reply is recoverable."""
    with _store('complete') as store:
        params = _session(store,ticket)
        _require(ticket['media_type']==media_type)
        prior = _head(store,ticket)
        if prior:
            return prior
        if not ticket['size']:
            raise OSError('empty object not yet visible')
        count = _count(ticket['size'])
        try:
            parts = _parts(store,ticket,params)
            _require(len(parts)==count)
            ordered = [{'PartNumber':n,'ETag':parts[n]} for n in range(1,count+1)]
            result = store.client.complete_multipart_upload(**params,MultipartUpload={'Parts':ordered})
        except OperationError:
            raise
        except Exception as error:
            # Concurrent finish or timeout after the storage service committed.
            _error('complete_unconfirmed',error)
            original = _head(store,ticket)
            if original:
                return original
            raise
        _identity(result,_key(store,ticket))
        ref = _head(store,ticket)
        if not ref:
            raise OSError('completed object not yet visible')
        _require(_etag(result.get('ETag')).strip('"')==ref['etag'].strip('"'))
        return ref


def abort(ticket):
    """Never delete a published object, including a zero-byte one."""
    with _store('abort') as store:
        params = _session(store,ticket)
        if not ticket['size']:
            return
        try:
            store.client.abort_multipart_upload(**params)
        except ClientError as error:
            if error.response.get('Error',{}).get('Code')!='NoSuchUpload':
                raise
