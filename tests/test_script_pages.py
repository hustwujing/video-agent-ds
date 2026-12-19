"""Full-version card pages have bounded bytes and no silent field truncation."""
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shared import script_pages as pages


class ScriptPages(unittest.TestCase):
    def test_pages_retain_all_fields_and_exact_line_identity(self):
        artifact = {'script_doc': {'title': '长篇', 'highlights': ['完整内容']},
            'characters_bible': [{'slot_id': 'A', 'name': '主角'}],
            'scenes': [{'scene_id': 's' + str(i), 'action_beat': '动作' * 4000,
                'dialogue_lines': [{'line_id': 'l' + str(i), 'slot_id': 'A',
                    'text': '台词' * 1000}]} for i in range(30)]}
        card = {'script_artifact': artifact, 'script_doc': artifact['script_doc'],
            'script_hash': 'a' * 64, 'script_task_id': 'b' * 32, 'script_revision': 2, 'script_version': 2}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pages.jsonl'
            frozen = pages.prepare(card, path)
            self.assertNotIn('script_artifact', frozen)
            self.assertEqual(frozen['script_hash'], card['script_hash'])
            data = path.read_bytes()
            self.assertGreater(len(frozen['script_pages']['pages']), 1)
            rows = []
            for start, size, digest in frozen['script_pages']['pages']:
                body = data[start:start + size]
                self.assertLessEqual(size, pages.PAGE_BYTES)
                self.assertEqual(pages.key(body), digest)
                page = json.loads(body)
                self.assertLessEqual(len(page['rows']), pages.PAGE_ROWS)
                rows.extend(page['rows'])
            self.assertEqual([(row['path'], row['value']) for row in rows],
                [(row['path'], row['value']) for row in pages.fields(artifact)])
            lines = [row for row in rows if 'line_id' in row]
            self.assertEqual([row['line_id'] for row in lines], ['l' + str(i) for i in range(30)])
            self.assertTrue(pages.has_line(frozen, 'l29'))
            self.assertFalse(pages.has_line(frozen, 'l30'))

    def test_maximum_line_ids_fit_card_without_exposing_original_ids(self):
        artifact = {'script_doc': {'title': '最大编号'}, 'scenes': [{'dialogue_lines': [
            {'line_id': f'{i:0128}', 'text': '对白'} for i in range(1024)]}]}
        with tempfile.TemporaryDirectory() as directory:
            frozen = pages.prepare({'script_artifact': artifact, 'script_doc': artifact['script_doc']},
                Path(directory) / 'pages')
            self.assertLess(len(json.dumps(frozen).encode()), 60000)
            self.assertEqual(len(base64.b64decode(frozen['script_line_keys'])), 1024 * 32)
            self.assertTrue(pages.has_line(frozen, f'{1023:0128}'))
            self.assertFalse(pages.has_line(frozen, f'{1024:0128}'))

    def test_control_characters_are_bounded_after_json_encoding(self):
        artifact = {'script_doc': {'title': '边界'}, 'scenes': [{'action_beat': '\x00' * 65536,
            'dialogue_lines': [{'line_id': 'l1', 'text': '🙂' * 16384}]}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pages'
            frozen = pages.prepare({'script_artifact': artifact, 'script_doc': artifact['script_doc']}, path)
            for start, size, digest in frozen['script_pages']['pages']:
                self.assertLessEqual(size, pages.PAGE_BYTES)
                self.assertEqual(pages.key(path.read_bytes()[start:start + size]), digest)

    def test_range_rejects_unknown_pages_and_invalid_manifest_before_io(self):
        ref = {'size': 100, 'sha256': 'a' * 64}
        manifest = {'schema': 1, 'object_ref': ref, 'pages': [[0, 100, pages.key(b'x' * 100)]]}
        self.assertEqual(pages.range_for(manifest, 0), (ref, [0, 99], pages.key(b'x' * 100)))
        for index in (-1, 1, True, '0'):
            with self.assertRaises(ValueError): pages.range_for(manifest, index)
        for size in (0, 101, pages.PAGE_BYTES + 1, True):
            invalid = {**manifest, 'pages': [[0, size, pages.key(b'x')]]}
            with self.assertRaises(ValueError): pages.range_for(invalid, 0)

    def test_small_card_remains_inline_and_malformed_line_index_fails_closed(self):
        card = {'script_artifact': {'scenes': []}, 'script_doc': {'title': '短稿'}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'pages'
            self.assertEqual(pages.prepare(card, path), card)
            self.assertFalse(path.exists())
        for encoded in ('!', 'AA==', base64.b64encode(b'x' * 32769).decode()):
            with self.assertRaises(ValueError): pages.has_line({'script_line_keys': encoded}, 'l1')

    def test_configured_page_bounds_and_equal_cluster_shares(self):
        from shared.runtime_config import allocation, value
        artifact = {'script_doc': {'title': '多页'}, 'scenes': [{'scene_id': 's1',
            'action_beat': '动作' * 8000, 'dialogue_lines': []}]}
        card = {'script_doc': artifact['script_doc'], 'script_artifact': artifact}
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', {
                'XIAOBAI_SCRIPT_PAGE_ROWS': '1', 'XIAOBAI_SCRIPT_PAGE_COUNT_LIMIT': '1'}):
            with self.assertRaisesRegex(ValueError, '分页内容超过'):
                pages.prepare(card, Path(directory) / 'pages')
        with patch.dict('os.environ', {'XIAOBAI_CLUSTER_SCRIPT_PAGE_TRANSFERS': '7', 'XIAOBAI_API_INSTANCE_COUNT': '3'}):
            self.assertEqual(allocation('CLUSTER_SCRIPT_PAGE_TRANSFERS', 'API_INSTANCE_COUNT'), 2)
        with patch.dict('os.environ', {'XIAOBAI_CLUSTER_SCRIPT_PAGE_TRANSFERS': '2', 'XIAOBAI_API_INSTANCE_COUNT': '3'}):
            self.assertEqual(allocation('CLUSTER_SCRIPT_PAGE_TRANSFERS', 'API_INSTANCE_COUNT'), 0)
        for name, bad in (('SCRIPT_PAGE_BYTES', '524289'), ('SCRIPT_PAGE_ROWS', '257'),
                          ('SCRIPT_PAGE_COUNT_LIMIT', '129'), ('SCRIPT_PREVIEW_BYTES', '8388609')):
            with patch.dict('os.environ', {'XIAOBAI_' + name: bad}), self.assertRaises(ValueError): value(name)


if __name__ == '__main__': unittest.main()
