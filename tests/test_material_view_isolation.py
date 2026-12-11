"""Overlapping reads of one CID/task must not delete each other's views."""
from contextlib import contextmanager
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from shared import library_paths

class Views(unittest.TestCase):
    def test_task_views_have_distinct_lifetimes(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(library_paths,'cache_root',return_value=Path(folder)), \
             patch.object(library_paths,'_view_marker'),patch.object(library_paths,'attach_task_refs'):
            a,_=library_paths.task_view('turn','same');b,_=library_paths.task_view('turn','same')
            self.assertNotEqual(a,b);self.assertTrue(a.exists());self.assertTrue(b.exists())

    def test_overlapping_conversation_views_survive_other_reader_cleanup(self):
        class Cursor:
            def execute(self,*a):pass
            def fetchall(self):return []
        @contextmanager
        def tx():yield Cursor()
        with tempfile.TemporaryDirectory() as folder,patch.object(library_paths,'cache_root',return_value=Path(folder)), \
             patch.object(library_paths,'_view_marker'),patch('shared.db.tx',tx), \
             patch('shared.materials.pin_runtime_dependencies'):
            with library_paths.pinned_conversation('same') as a:
                with library_paths.pinned_conversation('same') as b:
                    self.assertNotEqual(a,b)
                self.assertTrue(a.exists())
            self.assertFalse(a.exists())

if __name__=='__main__':unittest.main()
