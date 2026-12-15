"""Local SQLite bytes stay atomic through state changes, rollback and restart."""
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from shared import material_cache as cache
from shared.settings import DATA


class CacheCounter(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='cache-counter-')
        self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)
        paths=patch.object(cache,'cache_root',return_value=self.root);paths.start();self.addCleanup(paths.stop)
        cache.initialize()

    def total(self):
        with cache.connect() as state:
            actual=state.execute('SELECT total_ready_bytes FROM cache_meta WHERE rowid=1').fetchone()[0]
            expected=state.execute("SELECT COALESCE(SUM(size_bytes),0) FROM package_cache WHERE state='ready'").fetchone()[0]
        self.assertEqual(actual,expected);return actual

    def insert(self,state):
        state.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(1,1,'sha','path',123,'ready',0)")

    def test_all_state_transitions_and_delete_keep_exact_bytes(self):
        with cache.connect() as state:
            with state:self.insert(state)
            self.assertEqual(self.total(),123)
            with state:state.execute("UPDATE package_cache SET state='downloading'")
            self.assertEqual(self.total(),0)
            with state:state.execute("UPDATE package_cache SET state='ready',size_bytes=456")
            self.assertEqual(self.total(),456)
            with state:state.execute('DELETE FROM package_cache')
            self.assertEqual(self.total(),0)

    def test_rollback_restores_both_record_and_counter(self):
        with cache.connect() as state:
            with self.assertRaises(RuntimeError):
                with state:
                    self.insert(state)
                    raise RuntimeError('controlled exit')
        self.assertEqual(self.total(),0)

    def test_restart_retains_committed_counter_and_rejects_missing_projection(self):
        with cache.connect() as state:
            with state:self.insert(state)
        cache.initialize();self.assertEqual(self.total(),123)
        with cache.connect() as state:
            with state:state.execute('DELETE FROM cache_meta')
            with self.assertRaises(sqlite3.IntegrityError):
                with state:state.execute("UPDATE package_cache SET state='absent'")

    def test_v1_inventory_migration_preserves_packages_and_counts(self):
        with cache.connect() as state:
            with state:
                self.insert(state)
                for event in ('insert','update','delete'):state.execute('DROP TRIGGER cache_bytes_'+event)
                state.execute('UPDATE cache_meta SET total_ready_bytes=0,schema_version=1')
                state.execute('PRAGMA user_version=1')
        cache.initialize();self.assertEqual(self.total(),123)
        cache.initialize();self.assertEqual(self.total(),123)


if __name__=='__main__':unittest.main()
