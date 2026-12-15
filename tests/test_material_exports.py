"""Export protocol invariants; SQL/process integration lives in check_material_exports."""
import unittest

from shared import material_exports as exports


class ExportContract(unittest.TestCase):
    def test_selection_is_canonical_and_bounded(self):
        key = 'a' * 32
        self.assertEqual(exports.selection('selected', [key, key]), [key])
        for scope, ids in [('all', [key]), ('selected', []), ('selected', ['../x']), ('bad', [])]:
            with self.assertRaises(exports.ExportError):
                exports.selection(scope, ids)

    def test_archive_names_cannot_traverse_or_collide(self):
        first = {'kind': 'shared', 'slug': '../../角色', 'item_id': 1, 'item_version': 2}
        name = exports.archive_name(first)
        self.assertNotIn('..', name)
        self.assertTrue(name.endswith('-1-v2.zip'))
        self.assertNotEqual(name, exports.archive_name({**first, 'item_id': 2}))

    def test_public_status_never_exposes_storage_or_lease(self):
        row = dict(job_key='a'*32, scope='all', status='running', phase='packing', total=4,
                   processed=1, byte_count=123, revision=8, ctime=None, completed_at=None,
                   error=None, result_ref='secret', lease='secret', selection='secret')
        result = exports.public(row)
        self.assertEqual(result['processed'], 1)
        self.assertFalse({'result_ref', 'lease', 'selection'} & result.keys())

    def test_export_entry_respects_submit_control_and_resource_budgets(self):
        from shared.api_gate import Gate
        from shared.runtime_config import allocation, value, validate
        from unittest.mock import patch
        self.assertEqual(Gate.category('POST', '/api/library/exports'), 'submit')
        self.assertEqual(Gate.category('GET', '/api/library/exports'), 'control')
        self.assertEqual(Gate.category('POST', '/api/library/exports/key/cancel'), 'control')
        self.assertEqual(Gate.category('GET', '/api/library/exports/key/download'), 'resource')
        with patch.dict('os.environ', {'XIAOBAI_CLUSTER_LIBRARY_EXPORT_SLOTS':'5', 'XIAOBAI_MEDIA_WORKER_COUNT':'2'}):
            self.assertEqual(allocation('CLUSTER_LIBRARY_EXPORT_SLOTS', 'MEDIA_WORKER_COUNT'), 2)
        for name,invalid in (('LIBRARY_EXPORT_BATCH_SIZE','129'),('LIBRARY_EXPORT_BATCH_SIZE','0'),('LIBRARY_EXPORT_BATCH_PAUSE_MS','0'),('LIBRARY_EXPORT_POLL_SECONDS','0')):
            with patch.dict('os.environ',{'XIAOBAI_'+name:invalid}):
                with self.assertRaises(ValueError):validate()
        with patch.dict('os.environ',{'XIAOBAI_LIBRARY_EXPORT_POLL_SECONDS':'1'}):
            validate();self.assertEqual(value('LIBRARY_EXPORT_POLL_SECONDS'),1)
        with patch.dict('os.environ',{'XIAOBAI_LIBRARY_EXPORT_BATCH_SIZE':'16','XIAOBAI_LIBRARY_EXPORT_BATCH_PAUSE_MS':'200'}):
            self.assertEqual((value('LIBRARY_EXPORT_BATCH_SIZE'),value('LIBRARY_EXPORT_BATCH_PAUSE_MS')),(16,200))


if __name__ == '__main__':
    unittest.main()
