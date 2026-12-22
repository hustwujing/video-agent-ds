"""Local HTTP + child-process contracts; no public site or paid model requests."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import media_crawler as crawler, web_research as web
from shared import db, discovery_diagnostics as diagnostics, failure_diagnostics, telemetry
from shared.business import _forward_child_line
from shared.errors import Cancelled, Failure, OperationError
from shared.http_read import read_body


class BilibiliSearchOutcomes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patchers = [patch.object(failure_diagnostics, 'DATA', Path(self.temp.name)),
                         patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': '',
                                    'BILIBILI_CRAWLER_COOKIE': '', 'XIAOZHAN_INCENTIVE_BILIBILI_COOKIE': ''})]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.counts = Counter()
        self.content_type = 'application/json'
        self.replies = {
            '/spi': (200, {'data': {'b_3': 'owned'}}),
            '/nav': (200, {'code': -101, 'data': {'wbi_img': {
                'img_url': 'https://fixture.invalid/' + 'a'*32 + '.png',
                'sub_url': 'https://fixture.invalid/' + 'b'*32 + '.png'}}}),
            '/type': (200, {'code': 0, 'data': {'result': []}}),
            '/detail': (412, {'message': 'PRIVATE_RESPONSE_COOKIE'}),
        }
        self.interrupt = None
        case = self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                route = '/' + urlsplit(self.path).path.rsplit('/', 1)[-1]
                case.counts[route] += 1
                status, value = case.replies[route]
                raw = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', case.content_type)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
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

    def fetch(self, url, headers, timeout, maximum):
        parsed = urlsplit(url)
        self.assertEqual(parsed.hostname, 'api.bilibili.com')
        self.assertLessEqual(timeout, 10)
        self.assertLessEqual(maximum, 2*1024**2)
        target = f'http://127.0.0.1:{self.server.server_port}' + parsed.path
        request = Request(target, headers=headers)
        try:
            response = self.opener.open(request, timeout=2)
        except HTTPError as error:
            response = error
        with response:
            result = response.status, dict(response.headers), read_body(response, maximum, 2), url
        if self.interrupt and parsed.path.endswith(self.interrupt[0]):
            raise self.interrupt[1]
        return result

    def discover(self, *, articles=False):
        @diagnostics.observe
        def run():
            search = crawler.search_bilibili_articles if articles else crawler.search_bilibili_videos
            candidates = search('PRIVATE_QUERY', http_fetcher=self.fetch)
            return {'status': 'no_reliable_result' if not candidates else 'candidates_need_confirmation',
                    'video_candidates': candidates, 'next_action_rule': '请补充作品名、链接或上传素材。'}
        return run()

    def test_http_rejections_are_partial_and_actionable_without_retry(self):
        for articles in (False, True):
            for status, message in ((412, '拒绝'), (429, '频率'), (500, '服务'), (503, '服务')):
                with self.subTest(articles=articles, status=status):
                    self.counts.clear()
                    self.replies['/type'] = status, {'message': 'PRIVATE_RESPONSE_COOKIE'}
                    with self.assertLogs('xiaobai.events', level='INFO') as captured:
                        result = self.discover(articles=articles)
                    self.assertEqual(result['status'], 'search_incomplete')
                    self.assertEqual(result['warning_count'], 1)
                    warning = result['warnings'][0]
                    self.assertEqual(warning['data'], {'http_status': status})
                    self.assertIn(message, warning['message'])
                    self.assertEqual((warning['code'], warning['phase'], warning['retryable'], warning['side_effect_state']),
                                     ('discovery_source_unavailable', 'reference_research', False, 'none'))
                    self.assertIn('不能据此判断没有匹配结果', result['user_message'])
                    self.assertIn('文字澄清', result['next_action_rule'])
                    self.assertEqual(self.counts, {'/spi': 1, '/nav': 1, '/type': 1})
                    self.assertNotIn('PRIVATE', json.dumps(result) + '\n'.join(captured.output))

    def test_real_empty_is_not_refusal_or_partial_and_guest_keys_remain_usable(self):
        result = self.discover()
        self.assertEqual(result['status'], 'no_reliable_result')
        self.assertFalse(result['partial_result'])
        self.assertEqual(result['warnings'], [])
        self.assertNotIn('user_message', result)
        self.assertEqual(self.counts, {'/spi': 1, '/nav': 1, '/type': 1})

    def test_api_rejection_retains_bounded_code_not_upstream_body(self):
        self.replies['/type'] = 200, {'code': -352, 'message': 'PRIVATE_RESPONSE_COOKIE'}
        result = self.discover()
        self.assertEqual(result['warnings'][0]['data'], {'api_code': -352})
        self.assertIn('拒绝', result['user_message'])
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual(self.counts['/type'], 1)

    def test_bootstrap_and_nav_rejection_are_not_silent(self):
        for endpoint in ('/spi', '/nav'):
            with self.subTest(endpoint=endpoint):
                original = self.replies[endpoint]
                self.replies[endpoint] = 412, {}
                self.counts.clear()
                result = self.discover()
                self.assertEqual(result['warnings'][0]['data'], {'http_status': 412})
                self.assertTrue(result['partial_result'])
                self.assertEqual(self.counts[endpoint], 1)
                if endpoint == '/nav':
                    self.assertEqual(self.counts['/type'], 0)
                self.replies[endpoint] = original

    def test_malformed_and_missing_keys_are_unavailable_not_true_empty(self):
        for endpoint, response, reason in (
                ('/type', b'{bad', 'invalid_response'),
                ('/type', {'code': 0, 'data': {}}, 'invalid_response'),
                ('/nav', {'code': 0, 'data': {}}, 'missing_keys')):
            with self.subTest(endpoint=endpoint, reason=reason):
                original = self.replies[endpoint]
                self.replies[endpoint] = 200, response
                result = self.discover()
                self.assertEqual(result['warnings'][0]['reason'], reason)
                self.assertEqual(result['status'], 'search_incomplete')
                self.replies[endpoint] = original

    def test_cancel_lease_loss_unknown_and_unrelated_runtime_escape_each_stage(self):
        for endpoint in ('/spi', '/nav', '/type'):
            for error in (Cancelled(), db.LeaseLost(), OperationError(Failure(
                    'original_unknown', 'unknown', 'model_request', side_effect_state='unknown')),
                    RuntimeError('unrelated_programming_error')):
                with self.subTest(endpoint=endpoint, error=type(error).__name__):
                    self.counts.clear()
                    self.interrupt = endpoint, error
                    with self.assertRaises(type(error)) as caught:
                        self.discover()
                    self.assertIs(caught.exception, error)
                    self.assertEqual(self.counts[endpoint], 1)
                    if endpoint == '/spi':
                        self.assertEqual(self.counts['/nav'], 0)
                    if endpoint != '/type':
                        self.assertEqual(self.counts['/type'], 0)

    def test_detail_412_uses_same_public_warning_contract(self):
        @diagnostics.observe
        def run():
            try:
                web._fetch_bilibili_view_detail('BV1aa411c7xy', self.fetch)
            except web._BilibiliDetailHTTPError as error:
                diagnostics.record('discovery_source_unavailable', 'reference_source', error)
            return {'status': 'no_reliable_result'}
        result = run()
        self.assertEqual(result['warnings'][0]['data'], {'http_status': 412})
        self.assertIn('拒绝', result['user_message'])
        self.assertEqual(self.counts, {'/detail': 1})

    def test_info_child_projection_preserves_host_identity_and_safe_fields(self):
        source = '''from shared import telemetry
telemetry.event('reference.search_outcome',stage='video_search',reason='http_non200',outcome='unavailable',
    http_status=412,job_id='PRIVATE_CHILD_ID',query='PRIVATE_QUERY',body='PRIVATE_BODY',cookie='PRIVATE_COOKIE')
for bad in (True,'412',200,600):
    telemetry.event('reference.search_outcome',stage='video_search',reason='http_non200',outcome='unavailable',http_status=bad)
telemetry.event('reference.search_outcome',stage='PRIVATE',reason='http_non200',outcome='unavailable',http_status=412)
'''
        child = subprocess.run([sys.executable, '-c', source], cwd=ROOT, timeout=10, check=True,
                               capture_output=True, text=True,
                               env={**os.environ, 'XIAOBAI_SERVICE': 'edit-cli', 'XIAOBAI_LOG_LEVEL': 'INFO'})
        with telemetry.bind(job_id='owned-host-job'), self.assertLogs('xiaobai.events', level='INFO') as captured:
            for line in child.stderr.splitlines():
                _forward_child_line(line, 'reference-discover')
        self.assertEqual(len(captured.records), 1)
        row = json.loads(captured.records[0].getMessage())
        self.assertEqual(row['job_id'], 'owned-host-job')
        self.assertEqual((row['http_status'], row['retry_limit']), (412, 0))
        self.assertEqual(row['error_phase'], 'reference_metadata')
        self.assertEqual(captured.records[0].levelname, 'ERROR')
        self.assertNotIn('PRIVATE', json.dumps(row))

    def test_director_contract_requires_notice_and_no_automatic_repeat(self):
        prompt = (ROOT / 'dsh-worker/director.md').read_text()
        rule, = (line for line in prompt.splitlines() if 'partial_result=true' in line)
        self.assertIn('或 search_incomplete 时，先用 `user_message` 说明受影响来源，再展示可用候选', rule)
        self.assertIn('无候选可澄清、换源或上传，禁自动重搜', rule)
        self.assertIn('仅无来源错误且为空才说未找到', rule)

    def test_local_preview_failure_does_not_claim_remote_refusal(self):
        @diagnostics.observe
        def run():
            diagnostics.record('discovery_preview_unavailable', 'reference_grid', OSError('owned fixture'))
            return {'status': 'no_reliable_result'}
        result = run()
        self.assertEqual(result['status'], 'search_incomplete')
        self.assertIn('素材处理未完成', result['user_message'])
        self.assertNotIn('拒绝', result['user_message'])
        self.assertNotIn('无法访问', result['user_message'])


if __name__ == '__main__':
    unittest.main()
