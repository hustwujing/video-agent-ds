"""Offline contract: real cache leases and portable hydration; no cloud or SQL writes.

The SQL boundary is a strict read-only fixture, not production/MySQL evidence.
"""
from contextlib import contextmanager, ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from run_real_v6_video_acceptance import observation_material_view, workflow_class
from shared import db, library_paths, material_cache, material_search, objects, runtime_config
from shared.settings import DATA


class ObservationMaterialBinding(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=DATA / 'tmp')))
        self.cache = self.root / 'cache' / 'process-1-aaaaaaaaaaaa'
        self.sha = 'a' * 64
        self.package = self.cache / 'packages' / '17' / ('3-' + self.sha)
        self.package.mkdir(parents=True)
        (self.package / '.lease').touch(); (self.package / '.package.json').write_text('{}')
        (self.package / 'original.txt').write_text('original version 3')
        self.grants = [{'item_id': 17, 'item_version': 3}]
        self.revoked = False; self.queries = []; self.fds = []
        self.descriptor = {'kind': 'character', 'slug': 'exact-character', 'package_ref': {'size': 10, 'sha256': self.sha}, 'size_bytes': 10}
        self.stack.enter_context(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '1',
            'XIAOBAI_LIBRARY_CACHE_ROOT': str(self.root / 'cache'), 'XIAOBAI_BOS_BUCKET': ''}))
        self.stack.enter_context(patch.object(library_paths, 'cache_root', return_value=self.cache))
        self.stack.enter_context(patch.object(library_paths, 'cache_base', return_value=self.root / 'cache'))
        self.stack.enter_context(patch.object(material_cache, 'cache_root', return_value=self.cache))
        self.stack.enter_context(patch.object(material_cache, '_node', None))
        self.stack.enter_context(patch.object(material_search, '_state_cache', None))
        self.stack.enter_context(patch.object(db, 'tx', self.read_tx))
        self.stack.enter_context(patch.object(socket, 'create_connection', side_effect=AssertionError('No network in offline contract')))
        self.stack.enter_context(patch('shared.materials.inherit_conversation', side_effect=AssertionError('No repin')))
        self.stack.enter_context(patch('shared.materials.pin_runtime_dependencies', side_effect=AssertionError('No new refs')))
        material_cache.initialize()
        with material_cache.connect() as state:
            state.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(17,3,?,?,10,'ready',0)", (self.sha, str(self.package)))
        original_lease = material_cache.lease_package
        def lease(*args):
            package, fd = original_lease(*args); self.fds.append(fd); return package, fd
        self.stack.enter_context(patch.object(material_cache, 'lease_package', side_effect=lease))
        self.store = objects.ObjectStore(); self.store.local = self.root / 'objects'
        self.metadata = self.root / 'state.json'
        self.metadata.write_text(json.dumps({'material': objects.REPOSITORY + '/templates/characters/exact-character/original.txt'}))
        ref = objects.digest(self.metadata)
        destination = self.store.local / self.store.key(ref); destination.parent.mkdir(parents=True)
        destination.write_bytes(self.metadata.read_bytes()); self.manifest = {'state.json': ref}

    @contextmanager
    def read_tx(self):
        outer = self
        class Cursor:
            def execute(self, query, params=()):
                outer.queries.append((query, params))
                if not query.startswith('SELECT '):raise AssertionError('Observation attempted a SQL write')
                if 'FROM material_task_refs' in query:
                    if params[:2] != ('turn', 'original-turn'):raise AssertionError('Wrong original task')
                    self.rows = outer.grants
                elif 'FROM material_item_versions' in query:
                    if params != (17, 3):raise AssertionError('Exact original version changed')
                    self.rows = [{'descriptor': json.dumps(outer.descriptor), 'content_sha256': outer.sha}]
                elif 'FROM material_revocations' in query:self.rows = [{'revoked': 1}] if outer.revoked else []
                elif 'FROM material_release_state' in query:self.rows = [{'current_revision': 99}]
                elif 'FROM material_search_index_state' in query:self.rows = [{'active_collection': 'current-99', 'applied_revision': 99, 'state': 'ready', 'error': None}]
                else:raise AssertionError('Unexpected query: ' + query)
            def fetchone(self):return self.rows[0] if self.rows else None
            def fetchall(self):return self.rows
        yield Cursor()

    def assert_clean(self):
        self.assertEqual(list((self.cache / 'task-views').iterdir()), [])
        for fd in self.fds:
            with self.assertRaises(OSError):os.fstat(fd)
        with self.assertRaisesRegex(RuntimeError, '精确素材版本'):library_paths.current()

    def test_real_metadata_hydration_uses_original_package_not_current_revision(self):
        self.assertTrue(runtime_config.value('LIBRARY_SYNC_ENABLED'))
        with observation_material_view('original-turn') as view:
            self.store.hydrate(self.manifest, self.root / 'hydrated', portable=True)
            path = Path(json.loads((self.root / 'hydrated/state.json').read_text())['material'])
            self.assertEqual(path, view / 'characters/exact-character/original.txt')
            self.assertEqual(path.resolve(), self.package / 'original.txt')
            self.assertEqual(path.read_text(), 'original version 3')
            self.assertFalse((view / '.release.json').exists(), 'Observation must not bind current release')
        self.assert_clean()
        self.assertTrue(all(q.startswith('SELECT ') for q, _ in self.queries))
        self.assertFalse(any('FROM material_items ' in q or 'material_release_state' in q for q, _ in self.queries))

    def test_hydration_failure_closes_original_lease_and_removes_view(self):
        with self.assertRaisesRegex(ValueError, 'controlled hydrate failure'):
            with observation_material_view('original-turn'):
                raise ValueError('controlled hydrate failure')
        self.assert_clean()

    def test_configured_reporter_is_rejected_before_sql_or_cache_read(self):
        with patch.object(material_cache, '_node', 'worker-node'):
            with self.assertRaisesRegex(ValueError, 'unconfigured material cache reporter') as raised:
                with observation_material_view('original-turn'):self.fail('must reject')
        self.assertEqual(raised.exception.reason, 'material_cache_reporter_enabled')
        self.assertEqual(raised.exception.data, {'reporter_configured': True})
        self.assertEqual(self.queries, [])

    def test_absent_grants_do_not_rebuild_from_conversation(self):
        self.grants = []
        with self.assertRaisesRegex(ValueError, 'cannot repin') as raised:
            with observation_material_view('original-turn'):self.fail('must reject')
        self.assertEqual(raised.exception.reason, 'original_material_grants_missing')
        self.assertEqual(raised.exception.data, {'package_count': 0})
        self.assert_clean()

    def test_revoked_original_package_is_not_replaced_and_partial_view_is_removed(self):
        self.revoked = True
        with self.assertRaisesRegex(Exception, '强制下架'):
            with observation_material_view('original-turn'):self.fail('must reject')
        self.assert_clean()

    def test_workspace_observation_really_enters_binding_before_portable_hydrate(self):
        flow = workflow_class().__new__(workflow_class())
        flow.case = {'cid': 'original-cid', 'tid': 'original-turn', 'uid': 'owner'}
        flow.observation_only = True; flow.store = self.store; flow.report = {'observation': {}}
        outer = self
        class Cursor:
            def __enter__(self):return self
            def __exit__(self, *args):pass
            def execute(self, query, params):
                outer.assertEqual(params, ('original-cid',)); outer.assertTrue(query.startswith('SELECT owner_id,workspace'))
            def fetchone(self):return {'owner_id': 'owner', 'workspace': json.dumps(outer.manifest)}
        class Connection(Cursor):
            def cursor(self):return Cursor()
        with patch.object(db, 'connect', return_value=Connection()):
            with flow.workspace() as (root, manifest):
                self.assertEqual(manifest, self.manifest)
                material = Path(json.loads((root / 'state.json').read_text())['material'])
                self.assertEqual(material.read_text(), 'original version 3')
        self.assertFalse(root.exists()); self.assert_clean()

    def test_observation_failure_records_this_attempt_and_never_rewrites_source(self):
        import run_real_v6_video_acceptance as entry
        from run_real_generation_domains import Canary
        from v6_video_acceptance import SELECTORS, digest
        original = self.root / 'source.json'; output = self.root / 'observation.json'
        saved = {'case': SELECTORS['continuation'], 'fixture': {'cid': 'cid', 'tid': 'original-turn', 'uid': 'uid'},
                 'run_id': 'run', 'business_passed': True, 'error': 'old result',
                 'jobs': [{'job_id': 'original-job', 'selected': ['shot_01'], 'verified': True}],
                 'planned_targets': ['shot_01']}
        original.write_text(json.dumps(saved)); original.chmod(0o600); before = original.read_bytes()
        class Flow:
            save = Canary.save
            def verify_original(self, attempt):
                self.report['observation']['stage'] = 'workspace_metadata_hydration'
                raise RuntimeError('https://private.invalid/?token=do-not-persist')
        argv = ['entry', 'observe', '--case', 'continuation', '--output', str(original),
                '--observation-output', str(output)]
        with patch.dict(os.environ, {'UPDREAM_API_KEY': 'offline-contract-placeholder'}), \
                patch.object(entry, 'workflow_class', return_value=Flow), patch.object(sys, 'argv', argv):
            with self.assertRaises(RuntimeError):entry.main()
        observed = json.loads(output.read_text())
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(observed['source_journal_sha256'], digest(original))
        self.assertTrue(observed['observation_only']); self.assertFalse(observed['business_passed'])
        self.assertEqual(observed['observation']['status'], 'failed')
        self.assertEqual(observed['observation']['error_type'], 'RuntimeError')
        self.assertEqual(observed['observation']['stage'], 'workspace_metadata_hydration')
        self.assertEqual(observed['observation']['job_id'], 'original-job')
        self.assertNotIn('verified', observed['jobs'][0]); self.assertNotIn('error', observed)
        self.assertNotIn('private.invalid', output.read_text())
        self.assertEqual(observed['observation']['new_submissions'], 0)

    def test_original_lookup_failure_persists_safe_actual_fields_without_response_text(self):
        from run_real_v6_video_acceptance import require_original_lookup, ObservationValidationError
        diagnostic = {}
        reply = {'ok': True, 'data': {'task_id': 'different', 'status': 'processing',
                                     'private_text': 'never persist this response body'}}
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'), *sys.path]), \
                self.assertRaises(ObservationValidationError) as raised:
            require_original_lookup(reply, 'original-task', diagnostic=diagnostic)
        self.assertEqual(diagnostic, {'ok': True, 'status': 'processing', 'task_match': False})
        self.assertEqual(raised.exception.data, diagnostic)
        self.assertEqual(raised.exception.reason, 'original_provider_not_positively_completed')
        self.assertNotIn('private_text', json.dumps(diagnostic))


class VideoCredentialPreflight(unittest.TestCase):
    def test_missing_credentials_reject_start_and_observe_before_any_journal_or_fixture(self):
        import run_real_v6_video_acceptance as entry
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp') as folder:
            root = Path(folder)
            for action in ('start', 'observe'):
                for credential in (None, '', ' \t\n'):
                    with self.subTest(action=action, credential_state='absent' if credential is None else 'blank'), \
                            patch.dict(os.environ), patch.object(entry, 'workflow_class') as workflow, \
                            patch.object(entry, 'load_journal') as load, \
                            patch.object(socket, 'create_connection', side_effect=AssertionError('No network')):
                        if credential is None:os.environ.pop('UPDREAM_API_KEY', None)
                        else:os.environ['UPDREAM_API_KEY'] = credential
                        argv = ['entry', action, '--case', 'continuation', '--output', str(root / 'journal.json'),
                                '--observation-output', str(root / 'observation.json')]
                        with patch.object(sys, 'argv', argv), self.assertRaisesRegex(ValueError, 'Original media CLI credentials are missing'):
                            entry.main()
                        workflow.assert_not_called(); load.assert_not_called()
                        self.assertEqual(list(root.iterdir()), [])

    def test_plan_and_close_do_not_require_supplier_credentials(self):
        import run_real_v6_video_acceptance as entry
        with patch.dict(os.environ, {'UPDREAM_API_KEY': ''}):
            output = io.StringIO()
            with patch.object(sys, 'argv', ['entry', 'plan', '--case', 'duration45']), redirect_stdout(output):
                entry.main()
            self.assertEqual(json.loads(output.getvalue())['process_status'], 'not_run')
            with patch.object(sys, 'argv', ['entry', 'close', '--case', 'continuation', '--output', '/unused.json']), \
                    patch.object(entry, 'load_journal', side_effect=ValueError('close validation reached')) as load, \
                    self.assertRaisesRegex(ValueError, 'close validation reached'):
                entry.main()
            load.assert_called_once()


if __name__ == '__main__':unittest.main()
