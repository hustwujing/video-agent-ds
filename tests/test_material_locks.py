"""Exact-package cleanup races use only temporary data-disk trees."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import sqlite3
import fcntl,json,os,socket,tempfile,time
from pathlib import Path
import unittest
from unittest.mock import ANY,MagicMock,patch

from shared import library_paths,material_cache,material_sync
from shared.settings import DATA


class MaterialLocks(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='material-lock-test-');self.addCleanup(temporary.cleanup)
        self.base=Path(temporary.name);self.root=self.base/'process-current'
        self.paths=patch.multiple('shared.library_paths',cache_root=lambda:self.root,cache_base=lambda:self.base);self.paths.start();self.addCleanup(self.paths.stop)
        patcher=patch.multiple('shared.material_cache',cache_root=lambda:self.root);patcher.start();self.addCleanup(patcher.stop)
        sync_paths=patch.multiple('shared.material_sync',cache_root=lambda:self.root,cache_base=lambda:self.base);sync_paths.start();self.addCleanup(sync_paths.stop)
        material_cache.initialize()
        @contextmanager
        def transaction():yield MagicMock(rowcount=0)
        self.tx=patch('shared.db.tx',transaction);self.tx.start();self.addCleanup(self.tx.stop)

    def package(self,item=1,version=1):
        root=self.root/'packages'/str(item)/(str(version)+'-'+'0'*64);root.mkdir(parents=True);(root/'.lease').touch()
        (root/'.package.json').write_text(json.dumps({'item_id':item,'item_version':version}))
        with closing(material_cache.connect()) as state:
            with state:state.execute("INSERT INTO package_cache(item_id,item_version,content_sha256,package_path,size_bytes,state,last_access_at) VALUES(?,?,?,?,?,'ready',?)",
                                     (item,version,'0'*64,str(root),1024,int(time.time())-3600))
        return root

    def test_live_reader_prevents_delete(self):
        root=self.package();fd=os.open(root/'.lease',os.O_RDONLY);fcntl.flock(fd,fcntl.LOCK_SH)
        try:
            with patch.dict(os.environ,{'XIAOBAI_LIBRARY_PACKAGE_CACHE_TTL_SECONDS':'60'}),patch('shared.materials.has_active_reference',return_value=False):
                material_cache.cleanup();self.assertTrue(root.exists())
        finally:os.close(fd)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_PACKAGE_CACHE_TTL_SECONDS':'60'}),patch('shared.materials.has_active_reference',return_value=False):material_cache.cleanup()
        self.assertFalse(root.exists())

    def test_active_reference_prevents_delete(self):
        root=self.package()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_PACKAGE_CACHE_TTL_SECONDS':'60'}),patch('shared.materials.has_active_reference',return_value=True):material_cache.cleanup()
        self.assertTrue(root.exists())

    def test_abandoned_process_checks_each_exact_package(self):
        dead=self.base/'process-dead';package=dead/'packages/8'/('9-'+'0'*64);package.mkdir(parents=True);(package/'.lease').touch()
        (package/'.package.json').write_text('{"item_id":8,"item_version":9}');(dead/'.sync.lock').touch()
        (dead/'.owner.json').write_text(json.dumps({'hostname':socket.gethostname(),'pid':99999999,'start':'gone','node':'dead-node'}))
        with patch('shared.materials.has_active_reference',return_value=True) as active:material_sync.collect_abandoned();self.assertTrue(dead.exists());active.assert_called_once_with(ANY,8,9)
        with patch('shared.materials.has_active_reference',return_value=False):material_sync.collect_abandoned()
        self.assertFalse(dead.exists())

    def test_recreated_lease_never_inherits_old_fd(self):
        root=self.package();fd=os.open(root/'.lease',os.O_RDONLY);os.replace(root/'.lease',root/'.old-lease');(root/'.lease').touch()
        try:self.assertFalse(library_paths.same_lease_file(root,fd))
        finally:os.close(fd)

    def test_concurrent_cleanup_closes_readers_even_on_error(self):
        with closing(material_cache.connect()) as writer:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(material_cache.cleanup) for _ in range(32)]
                for future in futures:
                    future.result(timeout=10)
            with writer:
                writer.execute('DELETE FROM cache_meta WHERE rowid=1')
        with self.assertRaisesRegex(RuntimeError, 'Cache byte projection missing') as caught:
            material_cache.cleanup()
        self.assertIsNotNone(caught.exception)
        self.assertFalse(Path(str(material_cache.path()) + '-wal').exists())

    def test_setup_error_closes_connection(self):
        connection = sqlite3.connect(material_cache.path(), timeout=5)
        self.addCleanup(connection.close)
        connection.set_authorizer(lambda operation, *_: sqlite3.SQLITE_DENY
                                  if operation == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK)
        with patch.object(sqlite3, 'connect', return_value=connection):
            with self.assertRaises(sqlite3.DatabaseError):
                material_cache.connect()
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute('SELECT 1')


if __name__=='__main__':unittest.main()
