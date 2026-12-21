"""Local SQLite bytes stay atomic through state changes, rollback and restart."""
import gc
import os
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from shared import material_cache as cache
from shared.settings import DATA
from scripts.real_machine_hooks import DirectToolEvidence
from contextlib import closing
import uuid


class CacheCounter(unittest.TestCase):
    def setUp(self):
        run = uuid.uuid4().hex
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':run}))
        self.files = []
        temporary=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='cache-counter-'+run)
        self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)
        paths=patch.object(cache,'cache_root',return_value=self.root);paths.start();self.addCleanup(paths.stop)
        self.initialize()

    def initialize(self):
        path = self.trace.call('cache.initialize', cache.initialize,
                               lambda p: dict(result_category='database', result_count=int(p.is_file())))
        self.files.append(path.resolve())

    def tearDown(self):
        expected = {
            'test_zero_open_handles_after_repeated_cleanup': ('ic', []),
            'test_all_state_transitions_and_delete_keep_exact_bytes': ('itttt', []),
            'test_rollback_restores_both_record_and_counter': ('it', []),
            'test_restart_retains_committed_counter_and_rejects_missing_projection': ('iitx', [(1,1,'ready',123)]),
            'test_v1_inventory_migration_preserves_packages_and_counts': ('iitit', [(1,1,'ready',123)]),
        }
        sequence, rows = expected[self._testMethodName]

        def route():
            names = {'c':'cache.cleanup','i':'cache.initialize','t':'cache.counter','x':'cache.missing_projection'}
            self.assertEqual([r['name'] for r in self.trace.calls], [names[k] for k in sequence])
            return dict(matched_count=len(sequence))

        def identity():
            with closing(cache.connect()) as state:
                path = Path(state.execute('PRAGMA database_list').fetchone()[2]).resolve()
                self.assertEqual(path.parent, self.root.resolve())
                self.assertEqual(self.files, [path]*sequence.count('i'))
                self.assertEqual(state.execute('PRAGMA user_version').fetchone()[0], cache.SCHEMA_VERSION)
            return dict(matched_count=len(self.files))

        def unique():
            with closing(cache.connect()) as state:
                actual = state.execute('SELECT item_id,item_version,state,size_bytes FROM package_cache LIMIT 2')
                self.assertEqual([tuple(row) for row in actual], rows)
                triggers = state.execute("SELECT name FROM sqlite_master WHERE type='trigger' LIMIT 4")
                self.assertCountEqual([r[0] for r in triggers], ['cache_bytes_insert','cache_bytes_update','cache_bytes_delete'])
            return dict(resource_count=len(rows))

        self.trace.assertion('dedicated_tools_first', route)
        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('no_duplicate_side_effects', unique)

    def total(self):
        return self.trace.call('cache.counter', self.read_counter,
                               lambda size: dict(result_category='verified', actual_bytes=size))

    def read_counter(self):
        with closing(cache.connect()) as state:
            actual=state.execute('SELECT total_ready_bytes FROM cache_meta WHERE rowid=1').fetchone()[0]
            expected=state.execute("SELECT COALESCE(SUM(size_bytes),0) FROM package_cache WHERE state='ready'").fetchone()[0]
        self.assertEqual(actual,expected);return actual

    def insert(self,state):
        state.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(1,1,'sha','path',123,'ready',0)")

    def test_all_state_transitions_and_delete_keep_exact_bytes(self):
        with closing(cache.connect()) as state:
            with state:self.insert(state)
            self.assertEqual(self.total(),123)
            with state:state.execute("UPDATE package_cache SET state='downloading'")
            self.assertEqual(self.total(),0)
            with state:state.execute("UPDATE package_cache SET state='ready',size_bytes=456")
            self.assertEqual(self.total(),456)
            with state:state.execute('DELETE FROM package_cache')
            self.assertEqual(self.total(),0)

    def test_rollback_restores_both_record_and_counter(self):
        with closing(cache.connect()) as state:
            with self.assertRaises(RuntimeError):
                with state:
                    self.insert(state)
                    raise RuntimeError('controlled exit')
        self.assertEqual(self.total(),0)

    def test_restart_retains_committed_counter_and_rejects_missing_projection(self):
        with closing(cache.connect()) as state:
            with state:self.insert(state)
        self.initialize();self.assertEqual(self.total(),123)
        with closing(cache.connect()) as state:
            with state:state.execute('DELETE FROM cache_meta')
            def update():
                with state:
                    state.execute("UPDATE package_cache SET state='absent'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, '^cache byte projection missing$'):
                self.trace.call('cache.missing_projection', update, lambda _: dict(result_category='unexpected'),
                                failure=lambda exc: dict(error_code='projection_missing', error_phase='cache_update',
                                    reason='sqlite_trigger_abort') if isinstance(exc,sqlite3.IntegrityError) else {},
                                injection_point=self._testMethodName)

    def test_v1_inventory_migration_preserves_packages_and_counts(self):
        with closing(cache.connect()) as state:
            with state:
                self.insert(state)
                for event in ('insert','update','delete'):state.execute('DROP TRIGGER cache_bytes_'+event)
                state.execute('UPDATE cache_meta SET total_ready_bytes=0,schema_version=1')
                state.execute('PRAGMA user_version=1')
        self.initialize();self.assertEqual(self.total(),123)
        self.initialize();self.assertEqual(self.total(),123)

    def test_zero_open_handles_after_repeated_cleanup(self):
        database = str(cache.path().resolve())

        def repeated_cleanup():
            enabled = gc.isenabled()
            gc.disable()
            try:
                for _ in range(50):
                    cache.cleanup()
                    for descriptor in Path('/proc/self/fd').iterdir():
                        try:
                            target = os.readlink(descriptor)
                        except FileNotFoundError:
                            continue
                        self.assertFalse(target.startswith(database), target)
            finally:
                if enabled:
                    gc.enable()
            return 50

        self.trace.call('cache.cleanup', repeated_cleanup,
                        lambda count: dict(result_category='closed', result_count=count))


if __name__=='__main__':unittest.main()
