import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import library_paths,storage_budget


ROOT=Path(__file__).resolve().parents[1]


class NoSharedFiles(unittest.TestCase):
    def test_network_and_cluster_filesystems_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture=f'1 0 8:1 / / rw - xfs /dev/sda rw\n2 1 0:40 / {folder} rw - nfs4 server:/data rw\n'
            self.assertEqual(storage_budget.filesystem_type(folder,fixture),'nfs4')
        source=(ROOT/'shared/storage_budget.py').read_text()
        self.assertIn("not a shared filesystem",source)

    def test_each_process_has_a_distinct_cache_root(self):
        with patch.object(library_paths.os,'getpid',return_value=101):first=library_paths.cache_root()
        with patch.object(library_paths.os,'getpid',return_value=202):second=library_paths.cache_root()
        self.assertNotEqual(first,second)
        self.assertRegex(first.name,r'^process-101-[0-9a-f]{12}$')

    def test_online_workers_require_object_storage(self):
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaisesRegex(RuntimeError,'BOS_BUCKET'):
                storage_budget.require_shared_object_store()
        with patch.dict(os.environ,clear=True,XIAOBAI_BOS_BUCKET='isolated', XIAOBAI_BOS_ENDPOINT='http://shjd-boss.bilibili.co',
                XIAOBAI_BOS_ACCESS_KEY_ID='test', XIAOBAI_BOS_SECRET_ACCESS_KEY='test',
                XIAOBAI_BOS_REGION='test', XIAOBAI_BOS_PREFIX='fixture'):
            storage_budget.require_shared_object_store()
            for key in tuple(os.environ):
                with patch.dict(os.environ,{key:''}), self.assertRaises(RuntimeError):
                    storage_budget.require_shared_object_store()
            for key in ('XIAOBAI_BOS_ENDPOINT','XIAOBAI_BOS_PUBLIC_ENDPOINT','AWS_ENDPOINT_URL'):
                with patch.dict(os.environ,{key:'https://untrusted.invalid'}), self.assertRaises(RuntimeError):
                    storage_budget.require_shared_object_store()

    def test_persistent_schema_has_no_physical_cache_path(self):
        schema=(ROOT/'shared/schema.sql').read_text()+(ROOT/'shared/material_schema.sql').read_text()
        self.assertNotIn('package_path',schema)
        self.assertNotIn('cache_state_path',schema)
        for entry in ('api/main.py','dsh-worker/main.py','edit-worker/main.py'):
            self.assertIn('require_shared_object_store()', (ROOT/entry).read_text())


if __name__=='__main__':unittest.main()
