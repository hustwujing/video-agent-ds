"""Owned SQL and HTTP storage; sandbox file operations use a local fault fixture.

This proves input transfer contracts, not cloud sandbox/model availability.
"""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import shutil
import tempfile
import threading
import types
import unittest
from urllib.parse import urlsplit
import zipfile

from check_real_machine_expansion import RealMySQL
import agent_job
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, task_contract, telemetry
from shared.errors import OperationError
from shared.objects import ObjectStore
from shared.settings import DATA


class UploadHTTP:
    """Tiny bounded S3 endpoint enforcing the direct-upload ETag contract."""
    def __init__(self):
        self.objects = {}; self.gets = self.puts = self.pinned_empty = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_PUT(self):
                owner.puts += 1
                size = int(self.headers['Content-Length'])
                if not 0 <= size <= 1024**2:
                    self.send_error(413); return
                data = self.rfile.read(size)
                owner.objects[urlsplit(self.path).path] = (data, self.headers['Content-Type'])
                self.send_response(200); self.send_header('Content-Length', '0'); self.end_headers()

            def do_HEAD(self): self.get(head=True)
            def do_GET(self): self.get(head=False)

            def get(self, *, head):
                item = owner.objects.get(urlsplit(self.path).path)
                if item is None:
                    self.send_error(404); return
                data, media_type = item
                etag = '"' + hashlib.md5(data).hexdigest() + '"'
                if self.headers.get('If-Match', etag) != etag:
                    self.send_error(412); return
                if head and not data and self.headers.get('If-Match') == etag:
                    owner.pinned_empty += 1
                if not head: owner.gets += 1
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Content-Type', media_type)
                self.send_header('ETag', etag); self.end_headers()
                if not head: self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(timeout=2)


class LocalSandboxFiles:
    """Real file I/O behind the sandbox SDK file interface; no cloud calls."""
    def __init__(self, root): self.root = root; self.writes = 0
    def path(self, path):
        result = (self.root / str(path).lstrip('/')).resolve()
        if not result.is_relative_to(self.root.resolve()): raise ValueError('Outside fixture')
        return result
    def make_dir(self, path, **kwargs): self.path(path).mkdir(parents=True, exist_ok=True)
    def exists(self, path, **kwargs): return self.path(path).exists()
    def write(self, path, data, **kwargs):
        self.writes += 1
        with self.path(path).open('wb') as output: shutil.copyfileobj(data, output, 65536)
    def rename(self, source, target, **kwargs): self.path(source).replace(self.path(target))


class UploadedInputs(RealMySQL):
    def setUp(self):
        self.environment = dict(os.environ)
        self.addCleanup(self.restore_environment)
        self.http = UploadHTTP(); self.addCleanup(self.http.close)
        os.environ.update(XIAOBAI_BOS_BUCKET='owned', XIAOBAI_BOS_ENDPOINT=self.http.url,
                          XIAOBAI_BOS_ACCESS_KEY_ID='test', XIAOBAI_BOS_SECRET_ACCESS_KEY='test',
                          XIAOBAI_BOS_PREFIX='uploads', XIAOBAI_BOS_RETRIES='0')
        self.store = ObjectStore('bos')
        self.temp = tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='uploaded-inputs-')
        self.addCleanup(self.temp.cleanup)
        self.files = LocalSandboxFiles(Path(self.temp.name))
        self.sandbox = types.SimpleNamespace(files=self.files)
        _, self.cid, _, _ = self.conversation()
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'conversation_id':self.cid}))
        self.uploads = {}
        self.stages = []

    def tearDown(self):
        puts, stages, writes = {
            'test_direct_uploads_of_arbitrary_file_types_get_exact_digests':(6,6,6),
            'test_revision_reuses_frozen_bytes_and_recovery_rebuilds_missing_manifest':(1,3,2),
            'test_changed_upload_etag_fails_before_sandbox_file_delivery':(1,1,0),
            'test_foreign_conversation_cannot_stage_uploaded_bytes':(1,1,0),
        }[self._testMethodName]

        def identity():
            with db.tx() as cur:
                cur.execute('SELECT id,object_ref FROM assets WHERE conversation_id=%s LIMIT 7',(self.cid,))
                saved = {row['id']:db.decode(row['object_ref']) for row in cur.fetchall()}
            self.assertEqual(saved,{key:val[0] for key,val in self.uploads.items()})
            self.assertEqual(len(saved),puts)
            self.assertEqual(len(self.stages),stages if writes else 0)
            for item in self.stages:
                ref, digest = self.uploads[item['input_ref'].removeprefix('asset:')]
                self.assertEqual((item['ref'],item['sha256']),(ref,digest))
            return dict(matched_count=len(saved),expected_count=puts)

        def route():
            pairs = ['storage.direct_upload','sandbox.prepare_inputs']
            expected = pairs*puts + ['sandbox.prepare_inputs']*(stages-puts)
            self.assertEqual([call['name'] for call in self.trace.calls],expected)
            self.assertEqual([call['outcome'] for call in self.trace.calls],
                             ['completed']*(len(expected)-int(not writes)) + ([] if writes else ['failed']))
            return dict(matched_count=len(self.trace.calls),expected_count=len(expected))

        def unique():
            # Empty uploads verify size by HEAD only, before writing a zero-byte file.
            empty = sum(ref['size']==0 for ref,_ in self.uploads.values())
            self.assertEqual(self.http.pinned_empty,empty)
            self.assertEqual((self.http.puts,self.http.gets,self.files.writes),(puts,writes-empty,writes))
            self.assertFalse(list(Path(self.temp.name).rglob('*.pending')))
            return dict(submit_count=self.http.puts,resource_count=self.files.writes,expected_count=writes)

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

    def restore_environment(self):
        os.environ.clear(); os.environ.update(self.environment)

    def upload(self, name, raw, media_type='application/octet-stream'):
        aid, ref = self.trace.call('storage.direct_upload',lambda:self._upload(name,raw,media_type),
            lambda row:dict(result_category='etag_verified',actual_bytes=row[1]['size']))
        self.uploads[aid] = ref, hashlib.sha256(raw).hexdigest()
        return aid, ref

    def _upload(self, name, raw, media_type):
        aid = db.ident()
        ref = dict(storage='bos', prefix=self.store.prefix, object_id=db.ident(), size=len(raw))
        self.store.client.put_object(Bucket=self.store.bucket, Key=self.store.key(ref),
                                     Body=raw, ContentType=media_type)
        head = self.store.client.head_object(Bucket=self.store.bucket, Key=self.store.key(ref))
        self.assertEqual((head['ContentLength'], head['ContentType']), (len(raw), media_type))
        ref['etag'] = head['ETag']
        self.assertNotIn('sha256', ref)
        with db.tx() as cur:
            cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,%s,%s)',
                        (aid, self.cid, name, media_type, db.encode(ref)))
        return aid, ref

    def stage(self, aid, *, previous=(), cid=None, role='source'):
        spec = task_contract.normalize_request({'input_mode':'selected',
            'input_refs':[{'ref':'asset:'+aid, 'role':role}], 'upload_ids':[aid],
            'result_mode':'files', 'expected_artifacts':['result.bin']})
        def rejected(exc):
            if not isinstance(exc,OperationError):
                return {}
            return dict(error_code=exc.failure.code,error_phase=exc.failure.phase,reason=exc.failure.code,
                        data=dict(resource_count=self.files.writes))
        items = self.trace.call('sandbox.prepare_inputs',
            lambda:agent_job.prepare_inputs(self.sandbox, {'conversation_id':cid or self.cid}, spec,
                                            self.store, {}, previous=previous),
            lambda rows:dict(result_category='staged',result_count=len(rows),resource_count=self.files.writes),
            failure=rejected,injection_point=self._testMethodName)
        self.stages.extend(items)
        return items

    def test_direct_uploads_of_arbitrary_file_types_get_exact_digests(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as output: output.writestr('记录.txt', '星空航线')
        samples = [('图像.png', b'\x89PNG\r\n\x1a\n'+bytes(range(64)), 'image/png'),
                   ('记录.txt', '原样保留：星空航线\n'.encode(), 'text/plain'),
                   ('数据.bin', bytes(range(256))*3, 'application/octet-stream'),
                   ('备份.zip', archive.getvalue(), 'application/zip'),
                   ('无扩展名', b'\x00\xff\x01opaque', 'application/octet-stream'),
                   ('empty.dat', b'', 'application/octet-stream')]
        for name, raw, media_type in samples:
            with self.subTest(name=name):
                aid, ref = self.upload(name, raw, media_type)
                staged = self.stage(aid)
                self.assertEqual(len(staged), 1)
                item = staged[0]
                self.assertEqual(item['name'], name)
                self.assertEqual(item['ref'], ref)
                self.assertEqual(item['sha256'], hashlib.sha256(raw).hexdigest())
                self.assertEqual(item['size'], len(raw))
                self.assertEqual(self.files.path(item['local_path']).read_bytes(), raw)
                self.assertEqual(item['roles'], ['source'])

    def test_revision_reuses_frozen_bytes_and_recovery_rebuilds_missing_manifest(self):
        raw = b'change-independent-payload'; aid, _ = self.upload('parcel.dat', raw)
        first = self.stage(aid); reads, writes = self.http.gets, self.files.writes
        revised = self.stage(aid, previous=first, role='comparison')
        self.assertEqual(revised[0]['roles'], ['comparison', 'source'])
        self.assertEqual((self.http.gets, self.files.writes), (reads, writes))
        # A process can exit after upload but before its input manifest is saved.
        recovered = self.stage(aid)
        self.assertEqual(recovered[0]['sha256'], first[0]['sha256'])
        self.assertEqual(self.files.path(recovered[0]['local_path']).read_bytes(), raw)
        self.assertFalse(list(Path(self.temp.name).rglob('*.pending')))

    def test_changed_upload_etag_fails_before_sandbox_file_delivery(self):
        aid, ref = self.upload('measurements.csv', b'one,two\n')
        key = '/' + self.store.bucket + '/' + self.store.key(ref)
        self.http.objects[key] = (b'two,one\n', 'application/octet-stream')
        with telemetry.bind(reason='storage_read_failed'), self.assertRaises(OperationError) as caught:
            self.stage(aid)
        self.assertEqual(caught.exception.failure.code, 'storage_read_failed')
        self.assertEqual(self.files.writes, 0)

    def test_foreign_conversation_cannot_stage_uploaded_bytes(self):
        aid, _ = self.upload('private.bin', b'owned-input')
        _, other, _, _ = self.conversation()
        with self.assertRaises(OperationError) as caught: self.stage(aid, cid=other)
        self.assertEqual(caught.exception.failure.code, 'sandbox_input_missing')
        self.assertEqual((self.http.gets, self.files.writes), (0, 0))


if __name__ == '__main__': unittest.main(verbosity=2)
