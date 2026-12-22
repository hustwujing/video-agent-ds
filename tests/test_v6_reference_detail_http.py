"""Real isolated HTTP metadata faults; no public websites or paid model calls."""
from collections import Counter
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import web_research as web
from shared import db, discovery_diagnostics, failure_diagnostics
from shared.errors import Cancelled, Failure, OperationError
from shared.http_read import read_body

BV = 'BV1aa411c7xy'


class ReferenceDetailHTTP(unittest.TestCase):
    def setUp(self):
        self.counts = Counter()
        self.status = 412
        self.after_detail = None
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(failure_diagnostics, 'DATA', Path(self.temp.name)).start()
        # Isolated dependency fixture: never inherit a deployed job/lease.
        patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': ''}).start()
        os.environ.pop('XIAOBAI_BILI_SEARCH_DETAIL_ENABLED', None)
        case = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status, value):
                raw = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                route = urlsplit(self.path).path
                case.counts[route] += 1
                if route.endswith('/spi'):
                    self.reply(200, {'data': {'b_3': 'isolated-fixture'}})
                elif route.endswith('/nav'):
                    self.reply(200, {'data': {'wbi_img': {
                        'img_url': 'https://fixture.invalid/' + 'a' * 32 + '.png',
                        'sub_url': 'https://fixture.invalid/' + 'b' * 32 + '.png'}}})
                elif route.endswith('/search/type'):
                    self.reply(200, {'code': 0, 'data': {'result': [{
                        'bvid': BV, 'title': '雨后街角实拍', 'description': '真实检索元数据夹具',
                        'pic': '//fixture.invalid/cover.jpg', 'duration': '00:24',
                        'author': 'fixture-owner', 'typename': 'fixture-category',
                        'tag': '街角,雨后', 'play': 123, 'like': 7}]}})
                elif route.endswith('/view/detail'):
                    if case.status == 200:
                        self.reply(200, {'code': 0, 'data': {'View': {
                            'bvid': BV, 'cid': 345, 'title': '详情原题', 'duration': 24,
                            'pic': 'https://fixture.invalid/detail.jpg',
                            'pages': [{'cid': 345, 'page': 1, 'duration': 24}]}}})
                    else:
                        self.reply(case.status, {'not_logged': 'PRIVATE_REMOTE_BODY'})
                else:
                    self.reply(404, {'unexpected_route': True})

            def do_POST(self):
                case.counts['/responses'] += 1
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 32768:
                    self.reply(400, {})
                    return
                self.rfile.read(size)
                self.reply(200, {'output_text': json.dumps({'bvid_hints': [BV], 'summary': 'fixture'})})

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.opener = build_opener(ProxyHandler({}))
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def fetch(self, url, headers, timeout, maximum):
        parsed = urlsplit(url)
        self.assertEqual(parsed.hostname, 'api.bilibili.com')
        self.assertLessEqual(maximum, 2 * 1024**2)
        request = Request(self.origin + parsed.path + ('?' + parsed.query if parsed.query else ''), headers=headers)
        try:
            response = self.opener.open(request, timeout=min(timeout, 2))
        except HTTPError as error:
            response = error
        with response:
            raw = read_body(response, maximum, 2)
            result = response.status, dict(response.headers), raw, url
        if parsed.path.endswith('/view/detail') and self.after_detail:
            raise self.after_detail
        return result

    def responses(self, payload):
        request = Request(self.origin + '/responses', data=json.dumps(payload).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
        with self.opener.open(request, timeout=2) as response:
            return json.loads(read_body(response, 32768, 2))

    def native(self):
        return web.search_bilibili_videos('雨后街角', limit=2, http_fetcher=self.fetch)

    def stage(self, native):
        @discovery_diagnostics.observe
        def run():
            return web._run_stage1_search_once('雨后街角', '雨后街角 ' + BV, 'bilibili', '', 2,
                self.responses, self.fetch, precomputed_native_bili=native)
        return run()

    def test_disabled_enrichment_preserves_native_metadata_and_required_read(self):
        key = 'XIAOBAI_BILI_SEARCH_DETAIL_ENABLED'
        self.assertFalse(discovery_diagnostics.optional_detail_blocked())
        with patch.dict(os.environ, {key:'2'}), self.assertRaises(ValueError):
            discovery_diagnostics.optional_detail_blocked()
        with patch.dict(os.environ, {key:'0'}):
            result = self.stage(self.native())
            self.assertEqual(result['bili_details'][0]['bvid'], BV)
            self.assertFalse(result['partial_result'])
            self.assertEqual(self.counts['/x/web-interface/view/detail'], 0)
            self.status = 200
            self.assertEqual(web._fetch_bilibili_view_detail(BV, self.fetch)['cid'], 345)
            self.assertEqual(self.counts['/x/web-interface/view/detail'], 1)

    def test_policy_response_and_scope(self):
        import gzip
        import io
        html = ('<html><div class="txt-item err-default">由于触发哔哩哔哩安全风控策略，该次访问请求被拒绝。PRIVATE</div>').encode()
        link = 'https://www.bilibili.com/video/' + BV
        for raw, confirmed in ((gzip.compress(html), True), (b'<html>PRIVATE', False),
                               (gzip.compress(html + b'x'*65536), False), (b'\x1f\x8b', False)):
            with patch.object(web.urllib.request, 'build_opener') as factory:
                def reject(req, timeout):
                    raise HTTPError(req.full_url, 412, '', {'Content-Type':'text/html'}, io.BytesIO(raw))
                factory.return_value.open.side_effect = reject
                result = self.direct(link, web._default_http_fetch)
                self.assertEqual(factory.return_value.open.call_count, 1)
                self.assertIn('安全风控' if confirmed else '具体原因未确认', result['user_message'])
                self.assertNotIn('PRIVATE', str(result))
                self.assertFalse(discovery_diagnostics.optional_detail_blocked())

        @discovery_diagnostics.observe
        def mixed():
            for body in (b'', html):
                try:
                    web._fetch_bilibili_view_detail(BV, lambda url,*args:(412,{'content-type':'text/html'},body,url))
                except web.ReferenceSourceError as error:
                    discovery_diagnostics.record('discovery_source_unavailable', 'reference_source', error)
                self.assertEqual(discovery_diagnostics.optional_detail_blocked(), bool(body))
            self.assertFalse(discovery_diagnostics.bilibili_search_blocked())
            return {}
        result = mixed()
        self.assertEqual(len(result['warnings']), 2)
        self.assertIn('安全风控', result['user_message'])
        self.assertFalse(discovery_diagnostics.optional_detail_blocked())

    def test_confirmed_policy_skips_only_optional_enrichment_in_current_search(self):
        native = self.native()
        body = b'<div class="txt-item err-default">The request was rejected because of the bilibili security control policy.'
        @discovery_diagnostics.observe
        def run():
            try:
                web._fetch_bilibili_view_detail(BV, lambda url,*args:(412,{'content-type':'text/html'},body,url))
            except web.ReferenceSourceError as error:
                discovery_diagnostics.record('discovery_source_unavailable', 'reference_source', error)
            return self.stage(native)
        result = run()
        self.assertIn('安全风控', result['user_message'])
        self.assertEqual(result['bili_details'][0]['bvid'], BV)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 0)
        self.stage(native)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 1)

    def test_actual_412_preserves_original_wbi_metadata_and_one_model_request(self):
        native = self.native()
        original = deepcopy(native)
        with self.assertLogs('xiaobai.events', level='INFO') as logs:
            result = self.stage(native)
        self.assertEqual(native, original)
        self.assertEqual(len(result['bili_details']), 1)
        detail = {k: v for k, v in result['bili_details'][0].items() if k != '_relevance_score'}
        self.assertEqual(detail, original[0])
        self.assertEqual(detail['cid'], 0)  # No guessed detail/analysis identity.
        self.assertEqual(detail['url'], 'https://www.bilibili.com/video/' + BV + '/')
        self.assertTrue(result['partial_result'])
        self.assertEqual(result['warning_count'], 1)
        self.assertEqual(self.counts['/responses'], 1)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 1)
        self.assertEqual(self.counts['/x/web-interface/wbi/search/type'], 1)
        observed = [json.loads(row.getMessage()) for row in logs.records]
        error = next(row for row in observed if row['event'] == 'reference.detail_unavailable')
        self.assertEqual((error['status'], error['retry_limit'], error['side_effect_state']), (412, 0, 'none'))
        self.assertEqual(error['reason'], 'bilibili_detail_http_non200')
        self.assertNotIn('PRIVATE_REMOTE_BODY', json.dumps(observed))

    def direct(self, url, fetch):
        with patch.object(web, 'validate_public_http_url', side_effect=lambda target:target):
            return web.discover_reference(url=url, http_fetcher=fetch, responses_invoker=self.responses)

    def test_direct_link_http_errors_keep_source_and_action(self):
        for status, reason in ((412,'拒绝'),(429,'频率'),(503,'无法提供服务')):
            self.status = status
            for identity in (BV,'av456789'):
                with self.subTest(status=status,identity=identity):
                    result = self.direct('https://www.bilibili.com/video/' + identity, self.fetch)
                    self.assertEqual((result['status'], result['warning_count']), ('fetch_error',1))
                    self.assertEqual(result['warnings'][0]['data'],{'http_status':status})
                    self.assertIn(reason,result['user_message'])
                    self.assertIn('上传',result['user_message'])
                    self.assertEqual(result['video_candidates'],[])
                    self.assertNotIn('PRIVATE_REMOTE_BODY',str(result))
        self.assertEqual(self.counts['/x/web-interface/view/detail'],6)
        self.assertEqual(self.counts['/responses'],0)

    def test_direct_api_rejection_and_malformed_body_do_not_leak(self):
        for code, expected in ((-403,'fetch_error'),(-352,'fetch_error'),(-404,'not_found'),(None,'fetch_error')):
            def fetch(url,*args):
                return 200,{},json.dumps({'code':code,'message':'PRIVATE_REMOTE_BODY'}).encode(),url
            result = self.direct('https://www.bilibili.com/video/' + BV,fetch)
            self.assertEqual(result['status'],expected)
            self.assertNotIn('PRIVATE_REMOTE_BODY',str(result))
            if code in (-403,-352):
                self.assertEqual(result['warnings'][0]['data'],{'api_code':code})
            self.assertFalse(result['video_candidates'])
        self.assertEqual(self.counts['/responses'],0)

    def test_short_link_and_web_transport_errors_can_record_warnings(self):
        def fail(*args):
            raise OSError('PRIVATE_REMOTE_BODY')
        short = self.direct('https://b23.tv/quiet-hill',fail)
        self.assertTrue(short['partial_result'])
        self.assertEqual(short['status'],'search_incomplete')
        self.assertEqual(self.counts['/responses'],0)
        page = self.direct('https://example.org/quiet-hill',fail)
        self.assertTrue(page['partial_result'])
        self.assertEqual(page['status'],'knowledge_ready')
        self.assertEqual(self.counts['/responses'],1)
        self.assertNotIn('PRIVATE_REMOTE_BODY',str([short,page]))

    def test_other_actual_http_statuses_are_typed_and_never_retried(self):
        for status in (400, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=status):
                self.status = status
                with self.assertRaises(web._BilibiliDetailHTTPError) as caught:
                    web._fetch_bilibili_view_detail(BV, self.fetch)
                self.assertEqual(caught.exception.status, status)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 7)
        self.assertEqual(self.counts['/responses'], 0)

    def test_confirmed_candidate_refusal_is_actionable_without_triggering_analysis(self):
        with patch.object(web, 'load_research_record', return_value={'platform':'bilibili','bvid':BV}), \
                patch.object(web, '_fetch_bilibili_preview_stream') as preview, \
                patch.object(web, '_default_vlm_decompose') as model:
            for code, expected in ((412, '拒绝'), (429, '频率'), (503, '暂时无法提供服务')):
                self.status = code
                with self.subTest(status=code), self.assertRaises(OperationError) as raised:
                    web.prepare_reference_source('confirmed', http_fetcher=self.fetch)
                failure = raised.exception.failure
                self.assertEqual((failure.code, failure.phase), ('reference_source_unavailable','reference_metadata'))
                self.assertEqual((failure.retryable, failure.side_effect_state), (False,'none'))
                self.assertIn(expected, failure.message)
                self.assertIn('上传原视频', failure.guidance)
                self.assertNotIn('PRIVATE_REMOTE_BODY', str(failure.public()))
        preview.assert_not_called()
        model.assert_not_called()
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 3)

    def test_no_original_native_candidate_never_fabricates_a_reference(self):
        result = self.stage([])
        self.assertEqual(result['bili_details'], [])
        self.assertTrue(result['partial_result'])
        self.assertEqual(self.counts['/responses'], 1)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 1)

    def test_successful_detail_remains_real_detail_not_native_fallback(self):
        self.status = 200
        result = self.stage(self.native())
        self.assertEqual(result['bili_details'][0]['cid'], 345)
        self.assertEqual(result['bili_details'][0]['title'], '详情原题')
        self.assertFalse(result['partial_result'])
        self.assertEqual(self.counts['/responses'], 1)

    def test_cancel_after_actual_http_response_is_not_swallowed(self):
        self.after_detail = Cancelled()
        with self.assertRaises(Cancelled) as raised:
            self.stage(self.native())
        self.assertIs(raised.exception, self.after_detail)
        self.assertEqual(self.counts['/responses'], 1)
        self.assertEqual(self.counts['/x/web-interface/view/detail'], 1)

    def test_lease_loss_after_actual_http_response_is_not_swallowed(self):
        self.after_detail = db.LeaseLost()
        with self.assertRaises(db.LeaseLost) as raised:
            self.stage(self.native())
        self.assertIs(raised.exception, self.after_detail)
        self.assertEqual(self.counts['/responses'], 1)

    def test_unknown_model_failure_cannot_be_misclassified_as_metadata_http(self):
        error = OperationError(Failure('model_unknown', 'unknown', 'model_request', side_effect_state='unknown'))
        self.after_detail = error
        with self.assertRaises(OperationError) as raised:
            self.stage(self.native())
        self.assertIs(raised.exception, error)
        self.assertEqual(self.counts['/responses'], 1)

    def test_unrelated_runtime_failure_remains_failure(self):
        self.after_detail = RuntimeError('distinct local failure')
        with self.assertRaisesRegex(RuntimeError, 'distinct local failure'):
            self.stage(self.native())
        self.assertEqual(self.counts['/responses'], 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
