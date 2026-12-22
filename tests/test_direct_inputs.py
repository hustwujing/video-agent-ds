"""No network. Real local archive, PNG, H.264 MP4 and PCM WAV fixtures."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from shared import db, direct_inputs as di
from shared.errors import Cancelled, OperationError
from shared.objects import ObjectStore, WORKSPACE


OWNER = '1' * 32
CONVERSATION = '2' * 32
ASSET = '3' * 32
IMAGE = 'runs/run1/generated/d1_v1.png'
VIDEO = 'runs/run1/generated/s1_v2.mp4'
AUDIO = 'runs/uploads/audio.wav'


def ref(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def scope(parent):
    return di.InputScope.from_parent(parent, owner_id=OWNER, conversation_id=CONVERSATION)


def load(scope, bound, **kwargs):
    return scope.load(bound, **{'max_bytes': 500000, 'deadline': monotonic() + 10, **kwargs})


class DirectInputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = {}
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmp:
            for name in (IMAGE, VIDEO, AUDIO):
                path = Path(tmp) / Path(name).name
                source = 'sine=frequency=440' if name == AUDIO else 'color=black:s=64x64'
                extra = ['-frames:v', '1'] if name == IMAGE else []
                subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', source,
                                '-t', '0.3', '-threads', '1', *extra, str(path)], timeout=10, check=True)
                cls.data[name] = path.read_bytes()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(di, 'DATA', self.root / 'private'))
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_S3_BUCKET': '', 'XIAOBAI_BOS_BUCKET': ''}))
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'
        self.manifest = {name: ref(data) for name, data in self.data.items()}
        for name, data in self.data.items():
            for path in (self.root / name, self.store.local / self.store.key(self.manifest[name])):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        self.parent = dict(id=CONVERSATION, owner_id=OWNER, workspace=self.manifest)
        self.scope = scope(self.parent)
        self.design = dict(take_id='d1_v1', version=1, local_path=str(self.root / IMAGE))
        self.shot = dict(shot_id='s1', ref_images=[dict(local_path=WORKSPACE + '/' + IMAGE)],
                         source_clip_local=WORKSPACE + '/' + VIDEO,
                         ref_audios=[dict(local_path=WORKSPACE + '/' + AUDIO)],
                         takes=[dict(take_id='s1_v2', version=2, local_path=WORKSPACE + '/' + VIDEO)])
        self.state = dict(run_id='run1', design_image_stage=[dict(design_id='d1', takes=[self.design])],
                          video_shots=[self.shot])
        self.asset = dict(id=ASSET, conversation_id=CONVERSATION, media_type='image/png',
                          object_ref=db.encode(self.manifest[IMAGE]))

    def image(self, **kwargs):
        args = dict(run_id='run1', kind='image', item_id='d1', take_id='d1_v1', version=1, root=self.root)
        return self.scope.take(self.state, **{**args, **kwargs})

    def reference(self, kind, **kwargs):
        return self.scope.reference(self.state, run_id='run1', item_id='s1', kind=kind, **kwargs)

    def test_history_identity_portable_and_local_archive(self):
        original = self.image()
        loaded = load(self.scope, original, root=self.root, max_bytes=len(self.data[IMAGE]))
        self.assertEqual(loaded.identity(), original.identity())
        self.assertEqual(loaded.data, self.data[IMAGE])
        self.assertNotIn(str(self.root), json.dumps(loaded.identity()))
        self.assertNotIn('runs/', db.encode(loaded.identity()))
        self.design['local_path'] = WORKSPACE + '/' + IMAGE
        archived = load(self.scope, self.image(root=None), store=self.store, expected_sha256=loaded.sha256)
        self.assertEqual(db.fingerprint(archived.identity()), db.fingerprint(loaded.identity()))
        self.assertEqual(archived.data, loaded.data)
        self.assertEqual(list(di.DATA.iterdir()), [])

    def test_references_and_historical_video(self):
        for kind, name, mime in [('image', IMAGE, 'image/png'), ('video', VIDEO, 'video/mp4'),
                                 ('audio', AUDIO, 'audio/wav')]:
            result = load(self.scope, self.reference(kind), root=self.root)
            self.assertEqual((result.media_type, result.size), (mime, len(self.data[name])))
            self.assertEqual(result.sha256, self.manifest[name]['sha256'])
        historical = self.scope.take(self.state, run_id='run1', item_id='s1', kind='video',
                                     take_id='s1_v2', version=2)
        self.assertNotEqual(historical.identity(), self.reference('video').identity())
        self.assertEqual(load(self.scope, historical, root=self.root).data, self.data[VIDEO])

    def test_attachment_sha_and_preview_identity(self):
        bound = self.scope.asset(self.asset, kind='image')
        obj = dict(self.manifest[IMAGE], image_preview={'object_ref': self.manifest[VIDEO]})
        self.asset['object_ref'] = obj
        self.assertEqual(bound.identity(), self.scope.asset(self.asset, kind='image').identity())
        self.assertEqual(load(self.scope, bound, store=self.store).data, self.data[IMAGE])
        self.asset.update(media_type='image/jpeg')
        with self.assertRaises(OperationError):
            load(self.scope, self.scope.asset(self.asset, kind='image'), store=self.store)
        with self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

    def test_etag_version_and_sha_binding(self):
        obj = dict(object_id='4' * 32, storage='bos', prefix='test', etag='"abc"', size=len(self.data[IMAGE]))
        self.asset.update(object_ref=obj)
        bound = self.scope.asset(self.asset, kind='image')
        self.assertIsNone(bound.identity()['sha256'])

        def read(store, action, path, **kw):
            self.assertEqual((action, kw['ref']), ('get', obj))
            path.write_bytes(self.data[IMAGE])
            return obj

        with patch.object(di.storyboard_storage, 'run', side_effect=read):
            result = load(self.scope, bound, store=self.store)
            self.assertEqual(result.identity()['sha256'], self.manifest[IMAGE]['sha256'])
            with self.assertRaises(OperationError):
                load(self.scope, bound, store=self.store, expected_sha256='0' * 64)
        obj['etag'] = '"xyz"'
        self.assertNotEqual(self.scope.asset(self.asset, kind='image').identity(), bound.identity())
        del obj['etag']
        with self.assertRaises(OperationError):
            self.scope.asset(self.asset, kind='image')

    def test_permissions_and_scope_replay(self):
        for change in [dict(owner_id=ASSET), dict(id=ASSET), dict(is_deleted=1), dict(deletion_state='deleting')]:
            with self.assertRaises(OperationError):
                scope(dict(self.parent, **change))
        for change in [dict(conversation_id=ASSET), dict(is_deleted=1), dict(expires_at=1),
                       dict(object_ref={'url': 'https://invalid.example'}), dict(media_type='video/mp4')]:
            with self.assertRaises(OperationError):
                self.scope.asset(dict(self.asset, **change), kind='image')
        with self.assertRaises(OperationError):
            load(scope(self.parent), self.image(), root=self.root)

    def test_explicit_version_no_fallback(self):
        for change in [dict(version=True), dict(version=2), dict(take_id='d1_v2'), dict(run_id='run2'),
                       dict(item_id='d2'), dict(kind='audio')]:
            with self.assertRaises(OperationError):
                self.image(**change)
        self.state['design_image_stage'][0]['takes'].append(self.design.copy())
        with self.assertRaises(OperationError):
            self.image()

    def test_legacy_path_escape_and_reference_limits(self):
        row = self.shot['ref_images'][0]
        for path in [None, 'https://invalid.example/a', '/tmp/path', WORKSPACE + '/runs/other/output.png',
                     WORKSPACE + '/runs/uploads/../other.png', WORKSPACE + '/runs/uploads//file.png']:
            row.update(local_path=path, uploaded_url='https://invalid.example/b', task_id='legacy')
            with self.assertRaises(OperationError):
                self.reference('image')
        row.update(local_path=WORKSPACE + '/' + IMAGE, inactive_for_shot=True)
        with self.assertRaises(OperationError):
            self.reference('image')
        row.update(inactive_for_shot=False, sha256='0' * 64)
        with self.assertRaises(OperationError):
            self.reference('image')
        for index in [1, -1, True, None]:
            with self.assertRaises(OperationError):
                self.reference('audio', index=index)

    def test_read_budget_timeout_and_cancel(self):
        bound = self.image()
        for options in [dict(max_bytes=True), dict(max_bytes=len(self.data[IMAGE])-1),
                        dict(deadline=float('inf')), dict(deadline=monotonic()-1)]:
            with self.assertRaises(OperationError):
                load(self.scope, bound, root=self.root, **options)
        with patch.object(di, '_SLOTS', di.BoundedSemaphore(0)), self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

        def cancelled():
            raise Cancelled()

        with self.assertRaises(Cancelled):
            load(self.scope, bound, root=self.root, check=cancelled)
        with patch.object(di.process, 'run', side_effect=subprocess.TimeoutExpired('probe', 1)):
            with self.assertRaises(OperationError) as error:
                load(self.scope, bound, root=self.root)
            self.assertEqual(error.exception.failure.code, 'direct_input_timeout')
        self.assertEqual(list(di.DATA.iterdir()), [])

    def test_links_replaced_bytes_and_manifest(self):
        bound = self.image()
        path = self.root / IMAGE
        path.write_bytes(b'x' * len(self.data[IMAGE]))
        with self.assertRaises(OperationError) as error:
            load(self.scope, bound, root=self.root)
        self.assertEqual(error.exception.failure.code, 'direct_input_changed')
        path.unlink()
        target = self.store.local / self.store.key(self.manifest[IMAGE])
        for link in [path.hardlink_to, path.symlink_to]:
            link(target)
            with self.assertRaises(OperationError):
                load(self.scope, bound, root=self.root)
            path.unlink()
        path.write_bytes(self.data[IMAGE])
        self.manifest[IMAGE] = self.manifest[AUDIO]
        with self.assertRaises(OperationError):
            load(self.scope, bound, root=self.root)

    def test_missing_archive_has_safe_public_reason(self):
        obj = self.manifest[IMAGE]
        (self.store.local / self.store.key(obj)).unlink()
        with self.assertRaises(OperationError) as error:
            load(self.scope, self.image(), store=self.store)
        self.assertNotIn(obj['sha256'], str(error.exception))
        self.assertNotIn(str(self.root), str(error.exception))
        self.assertIsInstance(error.exception.__cause__, OperationError)

    def test_jpeg_mp3_and_design_stage(self):
        for name, kind, mime in [(IMAGE, 'image', 'image/jpeg'), (AUDIO, 'audio', 'audio/mpeg')]:
            path = (self.root / name).with_suffix('.jpg' if name == IMAGE else '.mp3')
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(self.root / name),
                            '-threads', '1', str(path)], timeout=10, check=True)
            key = str(path.relative_to(self.root))
            self.manifest[key] = ref(path.read_bytes())
            row = dict(local_path=WORKSPACE + '/' + key)
            if kind == 'image':
                self.state['design_image_stage'][0]['ref_images'] = [row]
                bound = self.scope.reference(self.state, run_id='run1', item_id='d1', kind='image',
                                             stage='design_image_stage')
            else:
                self.shot['ref_audios'] = [row]
                bound = self.reference(kind)
            loaded = load(self.scope, bound, root=self.root)
            self.assertEqual(loaded.media_type, mime)

    def test_cancel_during_process_releases_slot(self):
        slots = di.BoundedSemaphore(1)
        checks = 0

        def cancelled():
            nonlocal checks
            checks += 1
            if checks == 3:
                raise Cancelled()

        with patch.object(di, '_SLOTS', slots):
            with self.assertRaises(Cancelled):
                load(self.scope, self.image(), root=self.root, check=cancelled)
            self.assertEqual(list(di.DATA.iterdir()), [])
            self.assertEqual(load(self.scope, self.image(), root=self.root).media_type, 'image/png')

    def test_valid_digest_is_not_proof_of_decodability(self):
        for data in [self.data[IMAGE][:32], self.data[IMAGE] + b'overflow', self.data[IMAGE] * 2,
                     self.data[AUDIO], b'#EXTM3U\nhttps://invalid.example']:
            (self.root / IMAGE).write_bytes(data)
            self.manifest[IMAGE] = ref(data)
            with self.assertRaises(OperationError):
                load(self.scope, self.image(), root=self.root)


if __name__ == '__main__':
    unittest.main()
