"""Upload metadata survives cache eviction; re-registration verifies identity."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import uploads


class UploadCache(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cache = self.folder / 'uploads'; self.cache.mkdir()
        self.index = self.cache / 'index.json'
        self.enterContext(patch.multiple(uploads, UPLOADS_DIR=self.cache, INDEX_PATH=self.index,
                                        INDEX_LOCK_PATH=self.cache / '.index.lock'))

    def register(self, data=b'\x00arbitrary\xff', name='input'):
        source = self.folder / name; source.write_bytes(data)
        return uploads.register_upload_file(source, conversation_id='owned')

    def test_metadata_read_preserves_evicted_file_and_scope(self):
        entry = self.register(); before = self.index.read_bytes()
        Path(entry['local_path']).unlink()
        self.assertEqual(uploads.get_upload(entry['upload_id'], 'owned'), entry)
        self.assertEqual(uploads.list_uploads('other'), [])
        self.assertEqual(self.index.read_bytes(), before)

    def test_reregister_hydrates_original_identity_without_duplicate(self):
        entry = self.register(); Path(entry['local_path']).unlink()
        again = self.register()
        self.assertEqual(again, entry)
        self.assertEqual(len(uploads.list_uploads()), 1)
        self.assertEqual(Path(again['local_path']).read_bytes(), b'\x00arbitrary\xff')

    def test_empty_unknown_and_archive_files_remain_exact_bytes(self):
        for data, name in ((b'', 'empty'), (b'\x00\xff', 'input.blob'), (b'PK\x03\x04', 'archive.zip')):
            with self.subTest(name=name):
                entry = self.register(data, name)
                self.assertEqual(entry['kind'], 'file')
                self.assertEqual(Path(entry['local_path']).read_bytes(), data)

    def test_corrupt_oversized_duplicate_indexes_preserved_without_backups(self):
        entry = self.register()
        for raw in (b'{broken', b'x' * 1025,
                    json.dumps({'items':[entry, entry]}).encode()):
            self.index.write_bytes(raw)
            with patch.object(uploads, 'MAX_INDEX_BYTES', 1024):
                with self.assertRaises(RuntimeError): uploads.list_uploads()
            self.assertEqual(self.index.read_bytes(), raw)
            self.assertEqual(list(self.cache.glob('index.corrupt.*')), [])

    def test_cache_digest_mismatch_cannot_overwrite_original(self):
        entry = self.register(); before = self.index.read_bytes()
        Path(entry['local_path']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'): self.register()
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(Path(entry['local_path']).read_bytes(), b'changed')

    def test_capacity_rejection_preserves_index_and_existing_assets(self):
        self.register(); before = self.index.read_bytes(); files = sorted(self.cache.iterdir())
        with patch.object(uploads, 'MAX_INDEX_ITEMS', 1):
            with self.assertRaisesRegex(ValueError, 'item limit'): self.register(b'new', 'new')
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(sorted(self.cache.iterdir()), files)

    def test_scoped_id_collision_rejected_without_mutating_other_conversation(self):
        entry = self.register(); entry['conversation_id'] = 'other'
        self.index.write_text(json.dumps({'items':[entry]})); before = self.index.read_bytes()
        with self.assertRaisesRegex(ValueError, 'identity collision'): self.register()
        self.assertEqual(self.index.read_bytes(), before)


if __name__ == '__main__': unittest.main(verbosity=2)
