"""Lock races use only temporary data-disk trees, never real material caches."""
from contextlib import contextmanager
import fcntl,json,os,shutil,socket,tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from shared import library_paths as lp,material_sync as sync,materials
from shared.settings import DATA


class MaterialLocks(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='material-lock-test-')
        self.addCleanup(temporary.cleanup);self.base=Path(temporary.name)
        self.cache=self.base/'process-current';self.cache.mkdir();self.gate=False
        @contextmanager
        def transaction():
            try:yield object()
            finally:self.gate=False
        def state(cur):self.gate=True;return 1
        def targeted(cur,version):
            self.assertTrue(self.gate,'GC checked references without material-state lock')
            return False
        patches=[patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}),
                 patch('shared.material_sync.cache_root',return_value=self.cache),
                 patch('shared.material_sync.cache_base',return_value=self.base),
                 patch('shared.material_sync.ensure_revision',side_effect=self.ensure),
                 patch('shared.db.tx',transaction),patch('shared.materials.lock_state',side_effect=state),
                 patch('shared.materials.active_references',return_value={}),
                 patch('shared.materials.has_active_reference',side_effect=targeted)]
        for current in patches:current.start();self.addCleanup(current.stop)

    def ensure(self,version):
        root=self.cache/'releases'/f'v{version:020d}';root.mkdir(parents=True,exist_ok=True)
        (root/'.lease').touch();(root/'.release.json').write_text(json.dumps({'revision':version}))
        return root

    def assert_current_pin(self,pin):
        held=os.fstat(pin.fd);named=(pin.root/'.lease').stat()
        self.assertEqual((held.st_dev,held.st_ino),(named.st_dev,named.st_ino))

    def test_reader_retries_after_delete_and_rebuild(self):
        self.ensure(1);original=fcntl.flock;fired=False
        def scheduled(fd,operation):
            nonlocal fired
            if operation==fcntl.LOCK_SH and not fired:
                fired=True;self.assertEqual(sync.cleanup(2),[1]);self.ensure(1)
            return original(fd,operation)
        before=len(os.listdir('/proc/self/fd'))
        with patch('shared.library_paths.fcntl.flock',side_effect=scheduled):pin=lp.borrow(1)
        try:self.assertTrue(fired);self.assert_current_pin(pin)
        finally:pin.close()
        self.assertEqual(len(os.listdir('/proc/self/fd')),before)

    def test_reader_retries_when_path_disappears(self):
        root=self.ensure(1);original=fcntl.flock;fired=False
        def scheduled(fd,operation):
            nonlocal fired
            if operation==fcntl.LOCK_SH and not fired:
                fired=True;shutil.rmtree(root)
            return original(fd,operation)
        with patch('shared.library_paths.fcntl.flock',side_effect=scheduled):pin=lp.borrow(1)
        try:self.assert_current_pin(pin)
        finally:pin.close()

    def test_lock_exception_closes_fd_and_propagates(self):
        self.ensure(1);before=len(os.listdir('/proc/self/fd'))
        with patch('shared.library_paths.fcntl.flock',side_effect=RuntimeError('lock failure')):
            with self.assertRaisesRegex(RuntimeError,'lock failure'):lp.borrow(1)
        self.assertEqual(len(os.listdir('/proc/self/fd')),before)

    def test_cleaner_with_obsolete_fd_keeps_recreated_directory(self):
        root=self.ensure(1);original=fcntl.flock;fired=False;new_reader=[]
        def scheduled(fd,operation):
            nonlocal fired
            if operation==(fcntl.LOCK_EX|fcntl.LOCK_NB) and not fired:
                fired=True;root.rename(self.base/'replaced-old')
                self.ensure(1);(root/'new-data').write_text('keep')
                reader=os.open(root/'.lease',os.O_RDONLY);new_reader.append(reader);original(reader,fcntl.LOCK_SH)
            return original(fd,operation)
        try:
            with patch('shared.library_paths.fcntl.flock',side_effect=scheduled):self.assertEqual(sync.cleanup(2),[])
            self.assertEqual((root/'new-data').read_text(),'keep')
            materials.has_active_reference.assert_not_called()
        finally:
            for fd in new_reader:os.close(fd)

    def test_final_check_catches_new_reference_after_hint(self):
        root=self.ensure(1)
        def referenced(cur,version):self.assertTrue(self.gate);self.assertEqual(version,1);return True
        with patch('shared.materials.has_active_reference',side_effect=referenced) as targeted:
            self.assertEqual(sync.cleanup(2),[]);self.assertTrue(root.exists());targeted.assert_called_once()
        materials.active_references.assert_called_once()

    def test_live_local_reader_prevents_delete(self):
        root=self.ensure(1);pin=lp.borrow(1)
        try:self.assertEqual(sync.cleanup(2),[]);self.assertTrue(root.exists())
        finally:pin.close()
        self.assertEqual(sync.cleanup(2),[1]);self.assertFalse(root.exists())

    def test_reference_check_failure_keeps_cache_and_closes_fd(self):
        root=self.ensure(1);before=len(os.listdir('/proc/self/fd'))
        with patch('shared.materials.has_active_reference',side_effect=RuntimeError('database unavailable')):
            with self.assertRaisesRegex(RuntimeError,'database unavailable'):sync.cleanup(2)
        self.assertTrue(root.exists())
        self.assertEqual(len(os.listdir('/proc/self/fd')),before)

    def test_abandoned_cache_keeps_refs_and_checks_only_its_versions(self):
        root=self.base/'process-dead';root.mkdir()
        (root/'.owner.json').write_text(json.dumps({'hostname':socket.gethostname(),'pid':99999999,'start':'no-such-process'}))
        for version in (1,2):
            directory=root/'releases'/f'v{version:020d}';directory.mkdir(parents=True)
            (directory/'.lease').touch();(directory/'.release.json').write_text(json.dumps({'revision':version}))
        def referenced(cur,version):self.assertTrue(self.gate);return version==2
        with patch('shared.materials.active_references',side_effect=AssertionError('whole-library GC aggregation')):
            with patch('shared.materials.has_active_reference',side_effect=referenced) as targeted:
                sync.collect_abandoned();self.assertTrue(root.exists())
                self.assertEqual({call.args[1] for call in targeted.call_args_list},{1,2})
            original=shutil.rmtree
            def checked_delete(path):self.assertTrue(self.gate);return original(path)
            with patch('shared.material_sync.shutil.rmtree',side_effect=checked_delete):sync.collect_abandoned()
        self.assertFalse(root.exists())


if __name__=='__main__':unittest.main()
