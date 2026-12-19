"""Local boundary tests; these are not live-provider or capacity evidence."""
import json
import gzip
import io
import struct
from pathlib import Path
import sys
import tempfile
import subprocess
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

from shared.discovery_contract import validate_options
from shared.errors import OperationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import image_search, web_research


class DiscoveryContract(unittest.TestCase):
    def test_advertised_search_boundaries_match_server_admission(self):
        from tools import SCHEMAS
        for name, images, count in (('image_search', True, 'limit'),
                                    ('reference_discover', False, 'max_candidates')):
            properties = next(item for item in SCHEMAS if item['name'] == name)['inputSchema']['properties']
            for field in (count, 'page'):
                with self.subTest(tool=name, field=field):
                    bounds = properties[field]
                    for number in (bounds['minimum'], bounds['maximum'], bounds['default']):
                        self.assertEqual(validate_options({'query': 'sample', field: number}, images=images)[field], number)
                    for number in (bounds['minimum'] - 1, bounds['maximum'] + 1, True):
                        with self.assertRaises(ValueError):
                            validate_options({'query': 'sample', field: number}, images=images)
            if images:
                field = properties['exclude_keywords']
                keywords = ['x'*field['items']['maxLength']] * field['maxItems']
                self.assertEqual(validate_options({'query':'q','exclude_keywords':keywords},
                                                  images=True)['exclude_keywords'], [keywords[0]])
                with self.assertRaises(ValueError):
                    validate_options({'query':'q','exclude_keywords':keywords+['y']}, images=True)
            for task in properties['task_type']['enum']:
                self.assertEqual(validate_options({'query': 'sample', 'task_type': task}, images=images)['task_type'], task)
            with self.assertRaises(ValueError):
                validate_options({'query': 'sample', 'preferred_sites': ['example.com'] *
                                  (properties['preferred_sites']['maxItems'] + 1)}, images=images)

    def test_real_preview_has_labels_and_bounded_threads_on_linux(self):
        from test_v4_image_search import png
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data/tmp') as folder:
            root = Path(folder)
            source = root / 'source.png'; source.write_bytes(png(90))
            inputs = [{'local_path':str(source), 'ref_token':f'research_img:{i:012x}'} for i in range(8)]
            actual_run = subprocess.run
            with patch.multiple(web_research, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root), \
                 patch.object(web_research.subprocess, 'run', wraps=actual_run) as commands:
                output = web_research._build_labeled_preview_sheet(inputs, heading='Eight candidates')
            self.assertIsNotNone(output)
            self.assertEqual(web_research.parse_image_dimensions(Path(output).read_bytes()), (960, 1462))
            for call in commands.call_args_list:
                argv = call.args[0]
                self.assertEqual(argv[0], 'ffmpeg')
                for index, flag in enumerate(argv):
                    if flag in ('-threads', '-filter_threads', '-filter_complex_threads'):
                        self.assertEqual(argv[index + 1], '1')
                self.assertLessEqual(call.kwargs['timeout'], 10)
            # Decode the actual first label band; background alone would have zero color range.
            pixels = actual_run(['ffmpeg', '-v', 'error', '-threads', '1', '-i', output,
                '-filter_threads', '1', '-vf', 'crop=480:48:0:54', '-threads', '1',
                '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1'],
                capture_output=True, check=True, timeout=5).stdout
            self.assertGreater(max(pixels) - min(pixels), 100)
            self.assertFalse(list(root.glob('.preview_*')))

    def test_preview_total_deadline_stops_before_another_process(self):
        from test_v4_image_search import png
        from shared.discovery_diagnostics import observe
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.data/tmp') as folder:
            root = Path(folder); source = root / 'source.png'; source.write_bytes(png(90))
            @observe
            def make():
                return {'preview':web_research._build_labeled_preview_sheet([{'local_path':str(source)}])}
            with patch.multiple(web_research, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root), \
                 patch.object(web_research.time, 'monotonic', side_effect=[0, 21]), \
                 patch.object(web_research.subprocess, 'run') as process:
                result = make()
            self.assertIsNone(result['preview'])
            self.assertTrue(result['partial_result'])
            self.assertEqual(result['warnings'][0]['code'], 'discovery_preview_unavailable')
            process.assert_not_called()
            self.assertFalse(list(root.glob('.preview_*')))

    def test_preview_rejects_more_than_eight_inputs_before_render(self):
        with self.assertRaises(ValueError):
            web_research._build_labeled_preview_sheet([{}] * 9)

    def test_legacy_downloader_preserves_unknown_request(self):
        from shared.discovery_models import unresolved
        with patch.object(web_research, '_ensure_research_dirs'), \
             patch.object(web_research, 'download_public_reference_image', side_effect=unresolved()):
            with self.assertRaises(OperationError):
                web_research._download_image_candidates(
                    [('https://example.com/a.png', '', '', '', '')], fetch_fn=lambda *args: None)

    def test_compressed_http_body_cannot_expand_beyond_budget(self):
        from shared.http_read import decode_body
        self.assertEqual(decode_body(gzip.compress(b'original'), 100), b'original')
        with self.assertRaises(ValueError):
            decode_body(gzip.compress(b'x' * 100_000), 1024)
        with self.assertRaises(ValueError):
            decode_body(b'x' * 1025, 1024)
        with self.assertRaises((ValueError, OSError, EOFError)):
            decode_body(b'\x1f\x8btruncated', 1024)

    def test_http_reader_checks_size_and_total_time_between_chunks(self):
        from shared.http_read import read_body
        self.assertEqual(read_body(io.BytesIO(b'original'), 100, 1), b'original')
        with self.assertRaises(ValueError):
            read_body(io.BytesIO(b'x' * 101), 100, 1)
        with patch('shared.http_read.time.monotonic', side_effect=[0, 0, 2]):
            with self.assertRaises(TimeoutError):
                read_body(io.BytesIO(b'x'), 100, 1)

    def test_oversized_image_rejected_before_persisting_or_previewing(self):
        raw = b'\x89PNG\r\n\x1a\n' + b'\x00' * 8 + struct.pack('>II', 100_000, 100_000) + b'x' * 150
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.multiple(web_research, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root,
                                RESEARCH_IMAGES_INDEX=root / 'index.json'), \
                 patch.object(web_research, 'validate_public_http_url', side_effect=lambda u: u):
                with self.assertRaisesRegex(ValueError, '像素|尺寸'):
                    web_research.download_public_reference_image('https://example.com/image.png',
                        http_fetcher=lambda *args: (200, {}, raw, args[0]))
                self.assertEqual(list(root.iterdir()), [])
                source = root / 'legacy.png'; source.write_bytes(raw)
                with patch.object(web_research.subprocess, 'run') as render:
                    self.assertIsNone(web_research._build_labeled_preview_sheet([{'local_path':str(source)}]))
                    render.assert_not_called()

    def test_invalid_expansion_rejected_before_http(self):
        for changed in ({'limit': 9}, {'page': 21}, {'limit': True}, {'query': 'x' * 1001},
                        {'preferred_sites': ['example.com'] * 9}, {'exclude_tokens': ['x']},
                        {'exclude_keywords': ['x'] * 17}, {'exclude_keywords': ['x'*65]},
                        {'exclude_keywords': [' ']}, {'exclude_keywords': 'foo'},
                        {'task_type': 'video_meme'}, {'enable_site_guided': 'true'}):
            with self.subTest(changed=changed), patch.object(image_search, '_parallel') as fetch:
                with self.assertRaises(ValueError):
                    image_search.search_images(**{'query': 'sample', **changed})
                fetch.assert_not_called()

    def test_site_inputs_cannot_contain_credentials_or_private_ip(self):
        for site in ('http://127.0.0.1/', 'https://name:password@example.com/', 'file:///etc/passwd',
                     'https://example.com/?token=private', 'localhost'):
            with self.subTest(site=site), self.assertRaises(ValueError):
                validate_options({'query': 'sample', 'preferred_sites': [site]}, images=True)
        self.assertEqual(validate_options({'query': 'sample', 'preferred_sites': ['wiki.biligame.com/ys']},
                                         images=True)['preferred_sites'], ['wiki.biligame.com/ys'])

    def test_nested_search_uses_only_two_worker_threads(self):
        import threading
        barrier = Barrier(2)
        lock = Lock()
        threads = set()
        def inner(item):
            with lock:
                threads.add(threading.get_ident())
            return [item]
        def outer(item):
            barrier.wait(timeout=5)
            return image_search._parallel([item, item], inner, workers=8)
        self.assertEqual(image_search._parallel([1, 2], outer, workers=8), [1, 1, 2, 2])
        self.assertEqual(len(threads), 2)

    def test_unknown_model_error_cannot_be_hidden_as_empty_results(self):
        from shared.discovery_models import unresolved
        def request(_):
            raise unresolved()
        with self.assertRaises(OperationError):
            image_search._parallel([1], request)

    def test_corrupt_index_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = root / 'index.json'
            index.write_text('{broken')
            with patch.multiple(web_research, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root, RESEARCH_IMAGES_INDEX=index):
                with self.assertRaises(OperationError):
                    web_research._register_research_image('a' * 12, {})
            self.assertEqual(index.read_text(), '{broken')

    def test_index_limit_does_not_delete_history(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = root / 'index.json'
            original = json.dumps({'a' * 12: {'title': 'history'}})
            index.write_text(original)
            with patch.multiple(web_research, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root,
                                RESEARCH_IMAGES_INDEX=index, IMAGE_INDEX_MAX_RECORDS=1):
                with self.assertRaises(OperationError):
                    web_research._register_research_image('b' * 12, {})
            self.assertEqual(index.read_text(), original)

    def test_reference_record_cannot_escape_conversation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache = root / 'cache'
            cache.mkdir()
            outside = root / 'private.png'
            outside.write_bytes(b'not-an-authorized-image')
            index = cache / 'index.json'
            index.write_text(json.dumps({'a' * 12: {'local_path': str(outside)}}))
            with patch.multiple(web_research, RESEARCH_CACHE_DIR=cache, RESEARCH_IMAGES_INDEX=index):
                with self.assertRaises(ValueError):
                    web_research.resolve_research_image('research_img:' + 'a' * 12)


if __name__ == '__main__':
    unittest.main(verbosity=2)
