"""Plan and host transport over in-memory BOSS replies. No SDK network, services or SQL."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from shared import direct_bos, direct_local, direct_video_refs, run_state, storyboard_storage as storage
from shared.errors import OperationError
from shared.objects import digest
from test_direct_story import state
import test_workspace_object_transport as wire

for component in ('edit-worker', 'dsh-worker'):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / component))
import plan_uploads


class HostTransport(unittest.TestCase):
    connect = wire.WorkspaceTransport.connect
    requests = wire.WorkspaceTransport.requests
    key = wire.WorkspaceTransport.key
    tearDown = wire.WorkspaceTransport.tearDown

    def setUp(self):
        wire.WorkspaceTransport.setUp(self)
        self.enterContext(patch('botocore.client.BaseClient._make_api_call', side_effect=AssertionError('SDK')))
        self.enterContext(patch.object(storage.process, 'run', side_effect=self.child))
        self.deadline = monotonic() + 8
        self.direct = dict(storage='bos', prefix='owned', object_id='a' * 32,
                           size=len(self.data), etag='original')
        self.dest = self.root / 'original'
        self.tools = SimpleNamespace(cid='c' * 32, root=self.root, store=self.store)

    def child(self, args, **options):
        # Keep the actual parent framing, error propagation and native child transfer.
        request = json.loads(Path(args[-2]).read_bytes())
        self.assertLessEqual(request['transfer_deadline'], self.deadline)
        self.assertLessEqual(options['timeout'], 8)
        self.assertEqual(options['env']['XIAOBAI_MAX_UPLOAD_BYTES'],
                         str(storage.value('MAX_UPLOAD_BYTES')))
        try:
            result = dict(ok=True, ref=storage.transfer(request))
        except (ValueError, OperationError) as exc:
            result = storage._failed_response(exc)
        Path(args[-1]).write_text(json.dumps(result))
        return SimpleNamespace(returncode=0)


class PlanTransport(HostTransport):
    def fetch(self, ref):
        return storage.run(self.store, 'get', self.dest, ref=ref, deadline=self.deadline, purpose='plan_upload')

    def put(self):
        return storage.run(self.store, 'put', self.path, deadline=self.deadline, purpose='plan_upload')

    def test_register_reads_only_original_etag_and_seals_local_identity(self):
        self.replies = [wire.response(self.data)]
        def register(args, root, *, check):
            self.assertEqual(args[0], 'upload-add')
            source = Path(args[args.index('--path') + 1])
            self.assertEqual(source.read_bytes(), self.data)
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            return dict(sha256=self.ref['sha256'], kind='image', size_bytes=len(self.data),
                        upload_id='upl_' + self.ref['sha256'][:10])
        self.tools.cli = register
        row = dict(name='picture.png', media_type='image/png', object_ref=json.dumps(self.direct))
        with patch.dict(direct_local._POOLS, file=None):
            result = plan_uploads.register(self.tools, {'chosen':row}, check=lambda:None, deadline=self.deadline)
        self.assertEqual(result, {'chosen':'upl_' + self.ref['sha256'][:10]})
        self.assertEqual(self.requests(), [('GET', self.key(self.direct), b'')])
        self.assertIn(b'if-match: "original"', self.sent[0].lower())
        self.assertFalse(list(self.root.glob('.plan-input-*')))

    def test_video_binding_reads_exact_state_and_writes_new_content_once(self):
        original = state()
        run_state.write(self.path, original)
        key = 'runs/run/run_state.json'
        manifest = {key:digest(self.path)}
        self.replies = [wire.response(self.path.read_bytes()), wire.response()]
        payload = dict(shot_ids=['s'], image_reference_asset_id='a' * 32)
        selection = direct_video_refs.request(payload, limit=1)
        before, after, updated, _ = plan_uploads.compile_video_refs(
            self.tools, 'run', payload, selection, 'owner', manifest, check=lambda:None, deadline=self.deadline)
        self.assertEqual(original, before)
        self.assertEqual(after['plan_version'], original['plan_version'] + 1)
        self.assertEqual(direct_video_refs.attachments(after['video_shots'][0]), selection[1])
        read, write = self.requests()
        self.assertEqual(read, ('GET', self.key(manifest[key]), b''))
        self.assertEqual(write[:2], ('PUT', self.key(updated[key])))
        self.assertEqual(json.loads(write[2]), after)
        self.assertEqual(updated[key], dict(size=len(write[2]), sha256=sha256(write[2]).hexdigest()))
        self.assertFalse(list(self.root.glob('.plan-video-*')))

    def test_changed_tag_digest_forbidden_missing_and_redirect_leave_no_input(self):
        for ref, reply, code in (
            (self.direct, wire.response(self.data, tag=b'ETag: different\r\n'), 'stored_file_corrupt'),
            (self.direct, wire.response(status=412), 'stored_file_corrupt'),
            (dict(self.direct, sha256='0'*64), wire.response(self.data), 'stored_file_corrupt'),
            (self.ref, wire.response(bytes(len(self.data))), 'stored_file_corrupt'),
            (self.direct, wire.response(self.data[:-1]), 'stored_file_corrupt'),
            (self.ref, wire.response(self.data[:-1]), 'stored_file_corrupt'),
            (self.direct, wire.response(status=403), 'storage_access_denied'),
            (self.direct, wire.response(status=404), 'stored_file_missing'),
            (self.direct, wire.response(status=307), 'storage_read_failed')):
            with self.subTest(code=code):
                self.replies = [reply]
                with self.assertRaises(OperationError) as raised:
                    self.fetch(ref)
                self.assertEqual((raised.exception.failure.code, raised.exception.failure.phase), (code, 'plan_upload'))
                self.assertFalse(self.dest.exists())
        self.assertEqual(len(self.sent), 9)
        self.assertEqual(self.log.call_args.kwargs['boundary']['http_status'], 307)

    def test_one_readback_after_unknown_put_never_resends(self):
        for data in (self.data, bytes(len(self.data))):
            self.replies = [TimeoutError('fixture-private'), wire.response(data)]
            if data == self.data:
                self.assertEqual(self.put(), self.ref)
            else:
                with self.assertRaises(OperationError) as error:
                    self.put()
                self.assertEqual(error.exception.failure.side_effect_state, 'unknown')
                self.assertFalse(error.exception.failure.retryable)
        self.assertEqual(self.requests(), [('PUT', self.key(self.ref), self.data), ('GET', self.key(self.ref), b'')]*2)

    def test_attachment_maximum_does_not_relax_provider_maximum(self):
        ref = dict(self.direct, size=50_000_001)
        with patch.dict(os.environ, XIAOBAI_MAX_UPLOAD_BYTES='50000001'):
            self.replies = [wire.response(status=404)]
            with self.assertRaises(OperationError) as failed:
                self.fetch(ref)
            self.assertEqual(failed.exception.failure.code, 'stored_file_missing')
            with self.assertRaises(OSError):
                asyncio.run(direct_bos.fetch_bos(ref, self.dest, self.deadline))
        with patch.dict(os.environ, XIAOBAI_MAX_UPLOAD_BYTES='50000000'), self.assertRaises(OperationError):
            self.fetch(ref)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.dest.exists())

    def test_hydrate_checks_content_before_replacing_same_name(self):
        directory = self.root / 'runs/uploads'
        directory.mkdir(parents=True)
        target = directory / 'original.png'
        target.write_bytes(b'prior')
        name = 'runs/uploads/original.png'
        index = directory / 'index.json'
        row = dict(upload_id='upl_1234567890', local_path=str(target),
                   sha256=self.ref['sha256'], size_bytes=len(self.data))
        index.write_text(json.dumps(dict(items=[row])))
        args = ({'selected':row['upload_id']}, self.root, {name:self.ref}, self.store)
        self.replies = [wire.response(bytes(len(self.data))), wire.response(self.data)]
        with self.assertRaises(OperationError):
            plan_uploads.hydrate(*args, check=None, deadline=self.deadline)
        self.assertEqual(target.read_bytes(), b'prior')
        plan_uploads.hydrate(*args, check=None, deadline=self.deadline)
        self.assertEqual(target.read_bytes(), self.data)
        self.assertFalse(list(self.root.glob('.plan-upload-*')))
        self.assertEqual(self.requests(), [('GET', self.key(self.ref), b'')]*2)

    def test_missing_or_malformed_put_result_cannot_reuse_an_earlier_get(self):
        response = self.path.parent / '.transfer-response.json'
        for broken in (None, b'{', b'{"ok":true,"ref":{"size":1}}'):
            response.write_text(json.dumps(dict(ok=True, ref=self.ref)))
            def interrupted(*args, **kwargs):
                self.assertFalse(response.exists())
                if broken is not None:
                    response.write_bytes(broken)
                return SimpleNamespace(returncode=0)
            with patch.object(storage.process, 'run', side_effect=interrupted) as child:
                with self.assertRaises(OperationError) as failure:
                    self.put()
                self.assertEqual(failure.exception.failure.side_effect_state, 'unknown')
                child.assert_called_once()

    def test_child_will_not_open_an_alternate_target_or_local_store(self):
        request = dict(action='get', transfer_deadline=self.deadline, path=str(self.dest), ref=self.ref, profile=None, expected_bytes=len(self.data))
        for invalid in (dict(request, profile='other'), dict(request, expected_bytes=1), dict(request, byte_range=[1,10]),
                        dict(request, ref=dict(self.ref, prefix='alternate')), dict(request, transfer_deadline=float('nan'))):
            with self.assertRaises((ValueError, TimeoutError)):
                storage.transfer(invalid)
        with patch.dict(os.environ, XIAOBAI_BOS_BUCKET=''), self.assertRaises(RuntimeError):
            storage.transfer(request)
        self.dial.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_cancel_and_expired_deadline_release_slot_and_remove_partial_file(self):
        async def cancel():
            started = asyncio.Event()
            async def stalled(_):
                started.set()
                await asyncio.Future()
            self.replies = [stalled]
            task = asyncio.create_task(direct_bos.fetch_plan_attachment(self.direct, self.dest, self.deadline))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        asyncio.run(cancel())
        self.deadline = monotonic()-1
        with self.assertRaises(OperationError):
            self.fetch(self.direct)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.dest.exists())


class StoryboardTransport(HostTransport):
    def get(self, ref, purpose='storyboard', **kwargs):
        return storage.run(self.store, 'get', self.dest, ref=ref, deadline=self.deadline,
                           purpose=purpose, **kwargs)

    def test_storyboard_input_and_video_original_are_not_bound_to_worker_slots(self):
        from time import time
        import storyboard
        import video_analysis_job as analysis

        self.replies = [wire.response(self.data), wire.response(self.data), wire.response()]
        runtime = storyboard.Runtime(SimpleNamespace(check=None, root=self.root))
        self.addCleanup(runtime.store.client.close)
        runtime.deadline = self.deadline
        def preview(path, mode, **options):
            self.assertEqual(path.read_bytes(), self.data)
            self.assertEqual(mode, 'image')
            path.write_bytes(b'preview')
            return path
        with patch.dict(direct_local._POOLS, file=None), patch.object(storyboard, 'parse', side_effect=preview):
            images = runtime.images([{'name':'one', 'ref':self.direct}])
        self.assertEqual(images[0]['source_ref'], self.direct)
        with patch.object(analysis.video_analysis, 'model_scope', return_value={}), patch.object(analysis, 'require_space'):
            execution = analysis.Execution({'processing_started_at':int(time()*1000)}, self.root, self.store, None)
            execution.deadline = self.deadline
            original = execution.original_file(self.direct, 'input.mp4')
            self.assertEqual(original.read_bytes(), self.data)
            self.assertEqual(execution.transfer('put', original, large=True), self.ref)
        self.assertEqual(self.requests(), [('GET', self.key(self.direct), b'')]*2 +
                         [('PUT', self.key(self.ref), self.data)])
        self.assertTrue(all(b'if-match: "original"' in sent.lower() for sent in self.sent[:2]))

    def test_each_purpose_reads_original_and_reports_an_unconfirmed_write(self):
        for purpose in ('storyboard', 'video_analysis', 'video_analysis_media', 'script_writer',
                        'catalog_encoder', 'director_memory', 'agent_profile'):
            with self.subTest(purpose=purpose):
                self.replies = [wire.response(self.data), TimeoutError(), wire.response(status=404)]
                self.assertEqual(self.get(self.ref, purpose), self.ref)
                self.assertEqual(digest(self.dest), self.ref)
                with self.assertRaises(OperationError) as raised:
                    storage.run(self.store, 'put', self.path, deadline=self.deadline, purpose=purpose)
                failure = raised.exception.failure
                self.assertEqual((failure.side_effect_state, failure.retryable), ('unknown', False))
                self.assertEqual(self.requests()[-3:], [('GET', self.key(self.ref), b''),
                                 ('PUT', self.key(self.ref), self.data), ('GET', self.key(self.ref), b'')])
                self.assertEqual(self.log.call_args.args[0], purpose + '.storage_result')

    def test_script_reader_demands_signed_partial_response_and_exact_page_digest(self):
        from shared import script_pages
        page = b'{"rows":[1]}'
        start, size = 2, len(page)
        end = start + size - 1
        self.path.write_bytes(b'xx' + page + b'yy')
        ref = digest(self.path)
        manifest = dict(schema=1, object_ref=ref, pages=[[start, size, script_pages.key(page)]])
        tag = b'ETag: original\r\nContent-Range: bytes %d-%d/%d\r\n' % (start, end, ref['size'])
        def read():
            with patch.dict(os.environ, XIAOBAI_SCRIPT_WRITER_STORAGE_SECONDS='3'), \
                    patch.object(script_pages, 'DATA', self.root), patch.object(script_pages, 'require_space'):
                return script_pages.read(manifest, 0, store=self.store)
        self.replies = [wire.response(page, tag, 206)]
        self.assertEqual(read(), dict(rows=[1], index=0, count=1))
        header = self.sent[0].lower()
        self.assertIn(b'range: bytes=%d-%d' % (start, end), header)
        self.assertIn(b';range;', header)
        for response in (wire.response(page, tag), wire.response(page, status=206),
                         wire.response(page, tag.replace(b'bytes 2-', b'bytes 1-'), 206),
                         wire.response(page, tag.replace(b'ETag: original\r\n', b''), 206),
                         wire.response(page[:-1], tag, 206), wire.response(status=416)):
            self.replies = [response]
            with self.assertRaises(OperationError):
                read()
        self.replies = [wire.response(bytes(size), tag, 206)]
        with self.assertRaisesRegex(ValueError, '页面校验失败'):
            read()
        self.assertEqual(self.requests(), [('GET', self.key(ref), b'')]*8)
        self.assertFalse(list(self.root.glob('script-page-*')))

    def test_child_termination_cannot_publish_or_leave_partial_stage(self):
        import subprocess
        self.dest.write_bytes(b'prior')
        before = set(self.root.iterdir())
        def interrupted(args, **options):
            request = json.loads(Path(args[-2]).read_bytes())
            path = Path(request['path'])
            self.assertNotEqual(path, self.dest)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            path.write_bytes(b'partial')
            raise subprocess.TimeoutExpired(args, options['timeout'])
        with patch.object(storage.process, 'run', side_effect=interrupted), self.assertRaises(OperationError) as raised:
            self.get(self.direct, 'video_analysis_media')
        self.assertEqual(raised.exception.failure.code, 'video_analysis_media_storage_timeout')
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(self.dest.read_bytes(), b'prior')

    def test_frozen_object_limits_and_non_writer_range_do_not_contact_storage(self):
        with patch.dict(os.environ, XIAOBAI_MAX_UPLOAD_BYTES='1'):
            with self.assertRaises(OperationError):
                self.get(self.ref, 'video_analysis_media')
            # A narrower new upload policy must not invalidate the frozen session.
            self.replies = [wire.response(self.data)]
            self.assertEqual(self.get(self.ref, 'storyboard'), self.ref)
        for purpose in ('storyboard', 'video_analysis', 'script_writer'):
            with self.assertRaises(OperationError):
                self.get(dict(self.ref, size=storage.MAX_OBJECT_BYTES+1), purpose)
        with self.assertRaises(ValueError):
            self.get(self.ref, 'storyboard', byte_range=[0, 1])
        with self.assertRaises(ValueError):
            self.get(dict(self.ref, size=524289), 'script_writer', byte_range=[0,524288])
        self.assertEqual(len(self.sent), 1)

    def test_video_review_only_launches_with_unexpired_verified_original(self):
        import test_video_read_online as review
        from time import time
        worker = review.edit_main
        now = int(time() * 1000)
        asset_id = 'b' * 32
        row = dict(id=asset_id, name='sample.mp4', media_type='video/mp4', object_ref=json.dumps(self.direct))
        job = dict(id='a'*32, lease='c'*32, kind='video_read', payload=json.dumps(dict(asset_id=asset_id)),
                   run_id='', conversation_id='d'*32, phase='queued')
        self.enterContext(patch.object(worker, 'stage_workspace'))
        self.enterContext(patch.object(worker.media, 'inputs', return_value=[row]))
        self.enterContext(patch.object(worker.media, 'progress'))
        self.enterContext(patch.object(worker.media, 'phase'))
        self.enterContext(patch.dict(os.environ, XIAOBAI_VIDEO_REVIEW_TIMEOUT_SECONDS='5'))
        launch = self.enterContext(patch.object(worker, 'run_cli', return_value={'ok':True}))
        for start in (None, now-6000):
            job['processing_started_at'] = start
            with self.assertRaises(OperationError) as error:
                worker.process(job, self.root, self.store, {})
            self.assertEqual(error.exception.failure.code, 'video_review_deadline')
        self.dial.assert_not_called()
        job['processing_started_at'] = now
        self.replies = [wire.response(status=412), wire.response(self.data)]
        with self.assertRaises(OperationError) as error:
            worker.process(job, self.root, self.store, {})
        self.assertEqual(error.exception.failure.code, 'stored_file_corrupt')
        launch.assert_not_called()
        worker.process(job, self.root, self.store, {})
        launch.assert_called_once()
        args = launch.call_args.args[0]
        self.assertEqual(Path(args[args.index('--source')+1]).read_bytes(), self.data)
        self.assertEqual(self.requests(), [('GET', self.key(self.direct), b'')]*2)

    def job(self, kind='reference_analyze'):
        return dict(id='a'*32, lease='b'*32, conversation_id='c'*32, turn_id='d'*32, owner_id='e'*32,
                    run_id='', kind=kind, payload='{}', status='running', cancel_requested=False,
                    allocation_deadline=None)

    def test_failure_boundary_includes_http_in_private_receipt_only_for_original_lease(self):
        from shared import storage_failures
        for purpose, kind in (('video_review', 'video_read'), ('video_analysis_media', 'reference_analyze')):
            for status, code, ref in ((403, 'storage_access_denied', self.ref),
                                      (404, 'stored_file_missing', self.ref),
                                      (412, 'stored_file_corrupt', self.direct)):
                job = self.job(kind)
                parent = dict(id=job['conversation_id'], owner_id=job['owner_id'])
                self.replies = [wire.response(status=status)]
                with self.assertRaises(OperationError) as captured:
                    self.get(ref, purpose, job=job)
                error = captured.exception
                public = error.failure.public('trace')
                self.assertEqual(public['code'], code)
                self.assertEqual(public['phase'], purpose)
                self.assertEqual(public['side_effect_state'], 'none')
                self.assertFalse(public['retryable'])
                result = dict(error=public)
                for hidden in (str(status), self.ref['sha256'], str(self.ref['size']), 'OperationError', code, 'exit_code'):
                    self.assertNotIn(hidden, public['message'] + public['guidance'])
                def authorize(current=job, owner=parent):
                    return storage_failures.authorized(error, job, current, owner, result)
                internal = authorize()
                self.assertEqual(internal['object_bytes'], ref['size'])
                self.assertEqual(internal.get('sha256'), ref.get('sha256'))
                self.assertEqual(internal['boundary']['http_status'], status)
                self.assertEqual(internal['boundary']['exception_type'], 'OperationError')
                self.assertEqual(self.log.call_args.kwargs['boundary'], internal['boundary'])
                for private in (job['lease'], job['owner_id'], 'prefix', 'object_id', 'etag', 'fixture-'):
                    self.assertNotIn(private, str(internal))
                for field in ('id', 'conversation_id', 'turn_id', 'owner_id', 'lease', 'kind', 'status', 'cancel_requested'):
                    self.assertIsNone(authorize(dict(job, **{field:'other'})))
                for foreign in (None, dict(parent, owner_id='other'), dict(parent, id='other')):
                    self.assertIsNone(authorize(owner=foreign))
                job['lease'] = 'renewed'
                self.assertIsNone(authorize())

    def test_malformed_child_text_and_exit_status_never_reach_public_or_agent(self):
        from shared import storage_failures
        job = self.job('video_read')
        parent = dict(id=job['conversation_id'], owner_id=job['owner_id'])
        def invalid(args, **options):
            bad = 'fixture-private'
            self.assertNotIn(job['lease'], Path(args[-2]).read_text())
            Path(args[-1]).write_text(json.dumps(dict(ok=False, code=bad, error_type=bad, reason=bad,
                                                  boundary=dict(http_status=404, exception_type=bad, text=bad))))
            return SimpleNamespace(returncode=0)
        for child, expected in ((invalid, {'http_status':404}),
                                (lambda *a, **kw:SimpleNamespace(returncode=-9), {'returncode':-9})):
            with patch.object(storage.process, 'run', side_effect=child), self.assertRaises(OperationError) as caught:
                self.get(self.ref, 'video_review', job=job)
            public = caught.exception.failure.public()
            private = storage_failures.authorized(caught.exception, job, job, parent, dict(error=public))
            self.assertEqual(private['boundary'], expected)
            self.assertEqual(self.log.call_args.kwargs['boundary'], expected)
            self.assertNotIn('fixture-private', str((public,private)))
            for marker in ('exit_code','returncode','-9','404',self.ref['sha256']):
                self.assertNotIn(marker, str(public))

    def test_unknown_analysis_write_cannot_become_model_success_or_be_replayed(self):
        import subprocess
        from time import time
        import video_analysis_job as analysis
        job = self.job()
        job['processing_started_at'] = int(time()*1000)
        for wait in (False, True):
            scope = dict(task_id='a'*32, revision=1, artifact_ref=None, observed_source=None)
            if wait:
                scope['prepared'] = dict(metadata=dict(status='metadata_only_cannot_watch'))
            with patch.object(analysis.video_analysis, 'model_scope', return_value=scope):
                runner = analysis.Execution(job, self.root, self.store, None)
            runner.deadline = self.deadline
            self.replies = [TimeoutError(), wire.response(status=404)]
            errors = []
            with self.assertRaises(OperationError) as unknown:
                runner.archive({'summary':'合成数据'})
            errors.append(unknown.exception)
            self.assertEqual(unknown.exception.failure.code, 'storage_write_failed')
            self.assertEqual([item[0] for item in self.requests()[-2:]], ['PUT','GET'])
            self.assertEqual(self.requests()[-2][1], self.requests()[-1][1])
            with patch.object(storage.process,'run',side_effect=subprocess.TimeoutExpired('child', 1)), \
                    self.assertRaises(OperationError) as killed:
                runner.archive({'summary':'合成数据'})
            self.assertEqual(killed.exception.failure.code, 'video_analysis_storage_timeout')
            errors.append(killed.exception)
            for error in errors:
                self.assertEqual(error.failure.side_effect_state, 'unknown')
                self.assertIn('勿重复提交', error.failure.guidance)
                self.assertNotIn('_analysis_result', job)
                with patch.object(analysis.db, 'tx', side_effect=AssertionError('no requeue')):
                    self.assertFalse(analysis.video_analysis.defer_collection(job,error.failure))
            known = analysis.video_analysis.failure('video_analysis_storage_timeout','controlled')
            with patch.object(runner, 'transfer', side_effect=known), self.assertRaises(OperationError) as failed:
                runner.archive({'summary':'合成数据'})
            self.assertEqual(failed.exception.failure.side_effect_state, 'none' if wait else 'completed')
        self.assertEqual([r[0] for r in self.requests()], ['PUT','GET']*2)
