"""BOSS multipart control protocol. Stubbed SDK, real offline SigV4, no network."""
import os
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import patch

from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber

from shared import boss_upload as upload
from shared.errors import OperationError
from shared.objects import ObjectStore

IDENT = 'c'*32
TYPE = 'video/mp4'
PUBLIC = 'https://boss-shjd.biliapi.net'
ENDPOINT = 'http://shjd-boss.bilibili.co'
KEY = {'Bucket':'owned-bucket','Key':'owned/test/direct/'+IDENT}
SESSION = {**KEY,'UploadId':'fixture+/=session'}
SIZE = upload.PART_BYTES + 103
PARTS = [{'PartNumber':1,'Size':upload.PART_BYTES,'ETag':'"part1"'},
         {'PartNumber':2,'Size':103,'ETag':'"part2"'}]
MANIFEST = [{'PartNumber':p['PartNumber'],'ETag':p['ETag']} for p in PARTS]
ETAG = '"final-2"'


class Multipart(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_BOS_BUCKET':KEY['Bucket'], 'XIAOBAI_BOS_ENDPOINT':ENDPOINT,
            'XIAOBAI_BOS_PREFIX':'owned/test', 'XIAOBAI_BOS_PUBLIC_ENDPOINT':PUBLIC,
            'XIAOBAI_BOS_ACCESS_KEY_ID':'fixture', 'XIAOBAI_BOS_SECRET_ACCESS_KEY':'synthetic',
            'XIAOBAI_BOS_REGION':'test-only', 'AWS_CONFIG_FILE':os.devnull,
            'AWS_SHARED_CREDENTIALS_FILE':os.devnull,'AWS_EC2_METADATA_DISABLED':'true'}))
        self.enterContext(patch('boto3.DEFAULT_SESSION',None))
        self.network = self.enterContext(patch('botocore.httpsession.URLLib3Session.send',
                                               side_effect=AssertionError('unexpected SDK network')))
        self.store = ObjectStore('bos', retry_attempts=0)
        self.addCleanup(self.store.client.close)
        self.addCleanup(self.store.public_client.close)
        self.client = self.store.client

        def existing(service, *, endpoint_url, config, **kwargs):
            self.assertEqual(service,'s3')
            self.assertEqual(config.retries['max_attempts'],0)
            return {ENDPOINT:self.client, PUBLIC:self.store.public_client}[endpoint_url]

        self.enterContext(patch('boto3.client',side_effect=existing))
        self.stub = self.enterContext(Stubber(self.client))
        self.logs = self.enterContext(patch.object(upload,'report'))

    def tearDown(self):
        self.stub.assert_no_pending_responses()
        self.network.assert_not_called()
        for secret in ('synthetic', SESSION['UploadId'], 'X-Amz-Signature',PUBLIC):
            self.assertNotIn(secret,repr(self.logs.call_args_list))

    def begin(self):
        self.stub.add_response('create_multipart_upload',SESSION,{**KEY,'ContentType':TYPE})
        ticket = upload.begin(IDENT,SIZE,TYPE)
        self.assertEqual(ticket['upload_id'],SESSION['UploadId'])
        self.assertNotIn('url',ticket)
        return ticket

    def missing(self):
        self.stub.add_client_error('head_object','404',http_status_code=404,expected_params=KEY)

    def head(self, size=SIZE, media=TYPE, etag=ETAG):
        self.stub.add_response('head_object',{'ContentLength':size,'ContentType':media,'ETag':etag},KEY)

    def parts(self, rows=PARTS, **extra):
        result = {**SESSION,'Parts':rows,'IsTruncated':False,**extra}
        self.stub.add_response('list_parts',result,{**SESSION,'MaxParts':3})

    def mismatch(self, fn, *args, **kwargs):
        with self.assertRaises(OperationError) as error:
            fn(*args,**kwargs)
        self.assertEqual(error.exception.failure.code,'uploaded_object_mismatch')

    def test_presigned_exact_part_and_identity(self):
        ticket = self.begin()
        for number, amount in ((1,upload.PART_BYTES),(2,103)):
            receipt = upload.presign(ticket,number,ttl=17)
            parsed = urlsplit(receipt.pop('url'))
            self.assertEqual(receipt,dict(part_number=number,size=amount,headers={}))
            self.assertEqual(parsed.scheme+'://'+parsed.netloc,PUBLIC)
            self.assertEqual(parsed.path,'/'+KEY['Bucket']+'/'+KEY['Key'])
            query = parse_qs(parsed.query)
            self.assertEqual(query['partNumber'],[str(number)])
            self.assertEqual(query['uploadId'],[SESSION['UploadId']])
            self.assertEqual(query['X-Amz-SignedHeaders'],['content-length;host'])
            self.assertEqual(query['X-Amz-Expires'],['17'])
            self.assertEqual(query['X-Amz-Algorithm'],['AWS4-HMAC-SHA256'])
        for number in (False,0,3,'1'):
            self.mismatch(upload.presign,ticket,number,ttl=12)
        for ttl in (True,0,604801):
            self.mismatch(upload.presign,ticket,1,ttl=ttl)
        for changes in ({'target':'wrong'},{'prefix':'foreign'},{'upload_id':'\r\n'},{'size':True},
                        {'storage':'other'},{'object_id':'../unsafe'},{'key':'raw'}):
            self.mismatch(upload.presign,{**ticket,**changes},1,ttl=17)
        self.mismatch(upload.complete,ticket,'text/plain')

    def test_whole_manifest_uses_one_store_and_no_requests(self):
        ticket = self.begin()
        with patch.object(upload,'_store',wraps=upload._store) as opened:
            parts = upload.presign_all(ticket,ttl=25)
            opened.assert_called_once_with('presign')
        self.assertEqual([(p['part_number'],p['size']) for p in parts],[(1,upload.PART_BYTES),(2,103)])
        self.assertTrue(all(parse_qs(urlsplit(p['url']).query)['X-Amz-Expires']==['25'] for p in parts))

    def test_no_sigv2_or_unexpected_endpoint(self):
        ticket = self.begin()
        with patch.object(self.store.public_client.meta.config,'signature_version','s3'):
            with self.assertRaises(OperationError):
                upload.presign(ticket,1,ttl=10)
        with patch.object(self.store.public_client,'generate_presigned_url',return_value='https://foreign.invalid/'):
            with self.assertRaises(OperationError):
                upload.presign(ticket,1,ttl=10)

    def test_list_and_complete_trust_only_server_manifest(self):
        ticket = self.begin()
        self.missing()
        self.parts([PARTS[1]])
        self.assertEqual(upload.status(ticket),[2])
        self.missing()
        self.parts([dict(PARTS[0],Size=1),PARTS[1]])
        self.assertEqual(upload.status(ticket),[2])
        self.missing()
        self.parts(list(reversed(PARTS)))
        self.stub.add_response('complete_multipart_upload',{**KEY,'ETag':ETAG},
                               {**SESSION,'MultipartUpload':{'Parts':MANIFEST}})
        self.head()
        result = upload.complete(ticket,TYPE)
        self.assertEqual(result,dict(storage='bos',prefix='owned/test',object_id=IDENT,size=SIZE,etag=ETAG))
        self.head()
        self.assertEqual(upload.complete(ticket,TYPE),result)
        self.head()
        self.assertEqual(upload.status(ticket),[1,2])

    def test_incomplete_duplicate_foreign_and_truncated(self):
        ticket = self.begin()
        for rows, extra in (([],{}), ([PARTS[0]]*2,{}), ([dict(PARTS[0],Size=4),PARTS[1]],{}),
                            (PARTS,{'IsTruncated':True}), (PARTS,{'UploadId':'other'}),
                            (PARTS,{'Key':'foreign'}), ([dict(PARTS[0],ETag='bad token'),PARTS[1]],{})):
            self.missing()
            self.parts(rows,**extra)
            self.mismatch(upload.complete,ticket,TYPE)
        for params in (dict(size=10),dict(media='text/plain'),dict(etag='untrusted header')):
            self.head(**params)
            self.mismatch(upload.complete,ticket,TYPE)

    def test_lost_completion_and_concurrent_finish(self):
        ticket = self.begin()
        self.missing()
        self.parts()
        self.head()
        with patch.object(self.client,'complete_multipart_upload',
                          side_effect=ReadTimeoutError(endpoint_url=PUBLIC)) as commit:
            self.assertEqual(upload.complete(ticket,TYPE)['etag'],ETAG)
            commit.assert_called_once()
        self.missing()
        self.stub.add_client_error('list_parts','NoSuchUpload',http_status_code=404,
                                   expected_params={**SESSION,'MaxParts':3})
        self.head()
        self.assertEqual(upload.complete(ticket,TYPE)['etag'],ETAG)

    def test_auth_failure_is_not_absence_and_ambiguous_finish_is_not_replayed(self):
        ticket = self.begin()
        self.stub.add_client_error('head_object','AccessDenied',http_status_code=403,expected_params=KEY)
        with self.assertRaises(OperationError):
            upload.complete(ticket,TYPE)
        self.missing()
        self.parts()
        self.missing()
        with patch.object(self.client,'complete_multipart_upload',
                          side_effect=ReadTimeoutError(endpoint_url=PUBLIC)) as commit:
            with self.assertRaises(OperationError) as error:
                upload.complete(ticket,TYPE)
            self.assertEqual(error.exception.failure.side_effect_state,'unknown')
            self.assertNotIn(PUBLIC,str(error.exception))
            commit.assert_called_once()

    def test_abort_never_deletes_an_object(self):
        ticket = self.begin()
        self.stub.add_response('abort_multipart_upload',{},SESSION)
        upload.abort(ticket)
        self.stub.add_client_error('abort_multipart_upload','NoSuchUpload',http_status_code=404,
                                   expected_params=SESSION)
        upload.abort(ticket)

    def test_empty_object_has_no_browser_part(self):
        self.stub.add_response('put_object',{'ETag':'"empty"'},
                               {**KEY,'ContentLength':0,'ContentType':TYPE,'Body':b''})
        ticket = upload.begin(IDENT,0,TYPE)
        self.assertEqual(ticket['upload_id'],'')
        self.assertEqual(upload.status(ticket),[])
        self.assertEqual(upload.presign_all(ticket,ttl=25),[])
        self.mismatch(upload.presign,ticket,1,ttl=17)
        self.head(size=0,etag='"empty"')
        self.assertEqual(upload.complete(ticket,TYPE)['size'],0)
        upload.abort(ticket)
