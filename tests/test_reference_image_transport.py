"""Owned HTTP failures must not discard independent reference candidates."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import IncompleteRead, InvalidURL
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from test_v4_image_search import png, search, web
from shared import db, failure_diagnostics
from shared.discovery_diagnostics import observe, record
from shared.errors import Cancelled
from shared.discovery_models import unresolved
from scripts.real_machine_hooks import DirectToolEvidence

ROOT = Path(__file__).resolve().parents[1]


class ReferenceImageTransport(unittest.TestCase):
    def setUp(self):
        folder = ROOT / '.data/tmp'
        folder.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=folder)))
        self.enterContext(patch.object(failure_diagnostics, 'DATA', self.root))
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': ''}))
        self.enterContext(patch.multiple(web, RESEARCH_DIR=self.root, RESEARCH_CACHE_DIR=self.root,
                                      RESEARCH_IMAGES_INDEX=self.root / 'index.json'))
        self.enterContext(patch.object(web, 'validate_public_http_url', side_effect=self.validate))
        self.enterContext(patch('shared.vision.responses', side_effect=AssertionError('Unexpected model call')))
        self.requests, self.attempts = Counter(), Counter()
        self.image = png(93)
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                case.requests[self.path] += 1
                if self.path == '/broken.png':
                    self.wfile.write(b'NOT-HTTP\r\n\r\n')
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header('Content-Length', str(len(case.image)))
                self.end_headers()
                self.wfile.write(case.image)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.opener = build_opener(ProxyHandler({}))

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def validate(self, url):
        self.assertEqual(urlsplit(url).netloc, 'fixture.invalid')
        return url

    def fetch(self, url, headers, timeout, maximum):
        self.validate(url)
        path = urlsplit(url).path
        self.attempts[path] += 1
        target = f'http://127.0.0.1:{self.server.server_port}' + path
        with self.opener.open(target, timeout=2) as response:
            return response.status, dict(response.headers), response.read(maximum + 1), url

    def lookup(self, paths):
        return search.search_images('owned', task_type='real_photo', build_preview=False,
            enable_site_guided=False, enable_vlm_filter=False, limit=4, http_fetcher=self.fetch,
            prefetched_candidates=[{'image_url': 'https://fixture.invalid' + path,
                                    'title': 'owned'} for path in paths])

    def test_real_bad_candidates_preserve_good_image_and_private_causes(self):
        with DirectToolEvidence(self._testMethodName, {'job_id': 'owned-reference-images'}) as evidence:
            result = evidence.call('image.search',
                lambda: self.lookup(['/article (42).png', '/broken.png', '/valid.png']),
                lambda result: {'result_category': result['status'], 'result_count': len(result['images'])},
                injection_point='owned_reference_http_failures')
            self.assertEqual(len(result['images']), 1)
            self.assertEqual(Path(result['images'][0]['local_path']).read_bytes(), self.image)
            self.assertTrue(result['partial_result'])
            self.assertEqual(result['warning_count'], 2)
            warning = result['warnings'][0]
            self.assertEqual(warning['code'], 'discovery_image_unavailable')
            self.assertFalse(warning['retryable'])
            self.assertEqual(warning['side_effect_state'], 'none')
            saved = [json.loads(line) for line in
                     (self.root / 'diagnostics/discovery-failures.jsonl').read_text().splitlines()]
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]['reference'], warning['reference'])
            self.assertTrue(any(row['type'] in ('InvalidURL', 'BadStatusLine')
                                for row in saved[0]['exceptions']))
            self.assertNotIn('article (42)', json.dumps(result['warnings']))

            def verify_calls():
                self.assertEqual(self.attempts, {'/article (42).png': 1, '/broken.png': 1, '/valid.png': 1})
                self.assertEqual(self.requests, {'/broken.png': 1, '/valid.png': 1})
                return {'submit_count': sum(self.attempts.values()), 'expected_count': 3}

            evidence.assertion('dedicated_tools_first', verify_calls)
            evidence.assertion('no_duplicate_side_effects', verify_calls)
            def verify_identity():
                self.assertEqual(saved[0]['job_id'], 'owned-reference-images')
                self.assertEqual(saved[0]['reference'], warning['reference'])
                self.assertEqual(evidence.calls[0]['job_id'], saved[0]['job_id'])
                return {'matched_count': 1, 'expected_count': 1}
            evidence.assertion('original_identity_preserved', verify_identity)

    def test_real_all_invalid_urls_are_incomplete_with_specific_guidance(self):
        with DirectToolEvidence(self._testMethodName, {'job_id': 'owned-invalid-image-url'}) as evidence:
            result = evidence.call('image.search', lambda: self.lookup(['/article (42).png']),
                lambda result: {'result_category': result['status'], 'result_count': len(result['images'])},
                injection_point='owned_invalid_image_url')
            self.assertEqual(result['status'], 'search_incomplete')
            self.assertEqual(result['warnings'][0]['reason'], 'invalid_url')
            self.assertIn('图片地址格式无效', result['user_message'])
            self.assertEqual(result['warnings'][0]['stage'], 'image_download')

            def verify_calls():
                self.assertEqual(self.attempts, {'/article (42).png': 1})
                self.assertEqual(self.requests, {})
                return {'submit_count': 1, 'expected_count': 1}

            evidence.assertion('dedicated_tools_first', verify_calls)
            evidence.assertion('no_duplicate_side_effects', verify_calls)
            def verify_identity():
                saved = json.loads((self.root / 'diagnostics/discovery-failures.jsonl').read_text().splitlines()[0])
                self.assertEqual(saved['job_id'], 'owned-invalid-image-url')
                self.assertEqual(saved['reference'], result['warnings'][0]['reference'])
                self.assertEqual(evidence.calls[0]['job_id'], saved['job_id'])
                return {'matched_count': 1, 'expected_count': 1}
            evidence.assertion('original_identity_preserved', verify_identity)

    def test_original_fallback_and_reference_downloader_keep_valid_image(self):
        result = web.download_public_reference_image('https://fixture.invalid/article (42).png',
            fallback_url='https://fixture.invalid/valid.png', http_fetcher=self.fetch)
        self.assertEqual(Path(result['local_path']).read_bytes(), self.image)
        self.assertEqual(self.attempts, {'/article (42).png': 1, '/valid.png': 1})

        @observe
        def download():
            return {'images': web._download_image_candidates([
                ('https://fixture.invalid/broken.png', 'owned', '', 'web_image', ''),
                ('https://fixture.invalid/valid.png', 'owned', '', 'web_image', ''),
            ], fetch_fn=self.fetch)}

        result = download()
        self.assertEqual(len(result['images']), 1)
        self.assertEqual(result['warnings'][0]['code'], 'discovery_image_unavailable')
        self.assertEqual(result['warnings'][0]['reason'], 'http_protocol_error')

    def test_cancel_lease_loss_and_unknown_are_not_candidate_failures(self):
        for error in (Cancelled(), db.LeaseLost(), unresolved()):
            with self.subTest(error=type(error).__name__):
                with patch.object(web, 'download_public_reference_image', side_effect=error):
                    with self.assertRaises(type(error)):
                        self.lookup(['/valid.png'])
                    with self.assertRaises(type(error)):
                        web._download_image_candidates([
                            ('https://fixture.invalid/valid.png', '', '', '', '')], fetch_fn=self.fetch)

    def test_source_protocol_failure_is_local_and_cause_classification_is_bounded(self):
        def invalid(_):
            raise InvalidURL('PRIVATE_URL')
        @observe
        def run():
            return {'rows': search._parallel([0], invalid), 'status': 'no_reliable_result'}
        result = run()
        self.assertEqual(result['status'], 'search_incomplete')
        self.assertEqual(result['warnings'][0]['code'], 'discovery_source_unavailable')
        @observe
        def interrupted():
            try:
                raise IncompleteRead(b'PRIVATE_IMAGE', 100)
            except IncompleteRead as error:
                wrapped = ValueError('private wrapper')
                wrapped.__cause__ = error
                record('discovery_image_unavailable', 'image_download', wrapped)
            return {'status': 'no_image_found'}
        result = interrupted()
        self.assertEqual(result['warnings'][0]['reason'], 'incomplete_response')
        self.assertNotIn('PRIVATE', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
