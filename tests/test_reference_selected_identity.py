"""Offline selected-reference boundary tests. No website, model or database."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import web_research as web
from shared.errors import Cancelled, OperationError

BV = 'BV1aa411c7xy'


class SelectedVideoIdentity(unittest.TestCase):
    def setUp(self):
        self.record = {'platform': 'bilibili', 'bvid': BV, 'page_num': 1, 'cid': 0}
        self.enterContext(patch.object(web, 'load_research_record', return_value=self.record))
        self.enterContext(patch.object(web, 'load_shared_assets', return_value={}))
        self.preview = self.enterContext(patch.object(web, '_fetch_bilibili_preview_stream',
                                                     side_effect=AssertionError('unexpected playback')))
        self.frames = self.enterContext(patch.object(web, '_fetch_bilibili_videoshot',
                                                    side_effect=AssertionError('unexpected keyframes')))
        self.asr, self.model = Mock(), Mock()

    def read(self, page, fetch):
        ref = 'ref_bv_' + BV + (f'_p{page}' if page > 1 else '')
        return web.prepare_reference_source(ref, http_fetcher=fetch)

    def reject(self, page, fetch, calls):
        ref = 'ref_bv_' + BV + (f'_p{page}' if page > 1 else '')
        with self.assertRaises(OperationError) as caught:
            web.analyze_confirmed_reference(ref, True, http_fetcher=fetch,
                                            vlm_analyzer=self.model, asr_runner=self.asr)
        failure = caught.exception.failure
        self.assertEqual((failure.code, failure.phase, failure.retryable, failure.side_effect_state),
                         ('reference_source_unavailable', 'reference_metadata', False, 'none'))
        self.assertIn('上传原视频', failure.guidance)
        self.assertIsInstance(caught.exception.__cause__, web.ReferenceSourceError)
        self.assertEqual(caught.exception.__cause__.stage, 'detail')
        if '详情格式无效' in failure.message:
            self.assertIsInstance(caught.exception.__cause__.__cause__, ValueError)
        self.assertNotIn('PRIVATE', str(failure.public()))
        self.assertEqual(fetch.call_count, calls)
        for step in (self.preview, self.frames, self.asr, self.model):
            step.assert_not_called()
        return failure

    def detail(self, **fields):
        view = {'bvid': BV, 'cid': 100, 'title': 'PRIVATE', 'duration': 20, **fields}
        raw = json.dumps({'code': 0, 'data': {'View': view}}).encode()
        return Mock(return_value=(200, {}, raw, ''))

    def test_missing_or_conflicting_video_identity(self):
        for changes in ({'bvid': 'BV1aa411c7xz'}, {'bvid': ''}, {'bvid': None},
                        {'cid': 0}, {'cid': -1}, {'cid': True}, {'cid': '100'}, {'cid': 1.2},
                        {'pages': [{'page': 2, 'cid': 100}]}, {'pages': [{'cid': 222}]}):
            with self.subTest(changes=changes):
                self.reject(1, self.detail(**changes), 1)

    def test_no_fallback_on_incomplete_details(self):
        for raw in (b'{PRIVATE', b'\xff', b'{"code":0,"data":{"View":{"cid":123}}}',
                    b'{"code":0,"data":{"View":{"bvid":"BV1aa411c7xy"}}}'):
            with self.subTest(raw=raw):
                self.reject(1, Mock(return_value=(200, {}, raw, '')), 1)

    def test_second_page_cannot_borrow_first_cid(self):
        self.record['page_num'] = 2
        first = {'cid': 100, 'page': 1}
        for pages in ([], [first], [first, {}], [first, None], [first, {'cid': 0}],
                      [first, {'cid': 222, 'page': 1}], [first, {'cid': 222, 'page': '2'}],
                      [first, {'cid': 222, 'page': False}], {'cid': 222}):
            with self.subTest(pages=pages):
                self.reject(2, self.detail(pages=pages), 1)

    def test_bad_selected_record_stops_before_detail(self):
        for changes in ({'bvid': 'BV1aa411c7xz'}, {'page_num': 0}, {'page_num': 2},
                        {'page_num': True}, {'cid': -1}, {'cid': False}, {'cid': '100'},
                        {'ref_id': 'ref_bv_' + BV + '_p2'}):
            with self.subTest(changes=changes), patch.dict(self.record, changes):
                self.reject(1, Mock(), 0)

    def test_known_cid_and_exact_page_variants(self):
        self.preview.side_effect = None
        self.preview.return_value = Mock(spec=Path)
        self.preview.return_value.exists.return_value = True
        first = {'cid': 100}
        with patch.object(web, '_probe_reference_video', return_value={'duration_sec': 8}):
            for page, saved, details, expected in (
                    (1, 0, {}, 100), (1, 0, {'pages': [first]}, 100),
                    (2, 0, {'pages': [first, {'cid': 222}]}, 222),
                    (2, 0, {'pages': [first, {'cid': 222, 'page': 2}]}, 222),
                    (2, 345, {}, 345)):
                with self.subTest(page=page, saved=saved, details=details):
                    self.record.update(page_num=page, cid=saved)
                    fetch = self.detail(**details)
                    self.preview.reset_mock()
                    self.assertEqual(self.read(page, fetch)['status'], 'prepared')
                    self.assertEqual(fetch.call_count, 0 if saved else 1)
                    if not saved:
                        self.assertEqual(fetch.call_args.args[0],
                                         'https://api.bilibili.com/x/web-interface/view/detail?bvid=' + BV)
                        self.assertEqual(fetch.call_args.args[2:], (10, 2 * 1024 * 1024))
                    self.preview.assert_called_once()
                    self.assertEqual(self.preview.call_args.args[:2], (BV, expected))
                    self.assertEqual(self.preview.call_args.kwargs['page_num'], page)
                    self.frames.assert_not_called()

    def direct(self, path, fetch):
        with patch.object(web, 'validate_public_http_url', side_effect=lambda url: url), \
                patch.object(web, '_save_research_record') as save, \
                patch.object(web, '_relink_local_catalog', return_value=None), \
                patch.object(web, '_download_image_candidates', side_effect=AssertionError('unexpected cover')), \
                patch('shared.failure_diagnostics._append'):
            result = web.discover_reference(url='https://www.bilibili.com/video/' + path,
                                            http_fetcher=fetch, responses_invoker=self.model)
        self.model.assert_not_called()
        self.preview.assert_not_called()
        self.frames.assert_not_called()
        return result, save

    def test_direct_link_rejects_before_saving_wrong_identity(self):
        for path, changes, calls in [
            (BV + '/?p=2', {'pages': [{'cid': 100}, {}]}, 1),
            (BV + '/?p=2', {'pages': [{'cid': 100}]}, 1),
            (BV + '/?p=2', {'pages': [{'cid': 100}, {'cid': 222, 'page': 1}]}, 1),
            (BV, {'bvid': 'BV1aa411c7xz'}, 1), ('av456789', {'aid': 123456}, 1),
            (BV + '/?p=', {}, 0), (BV + '/?p=0', {}, 0), (BV + '/?p=1&p=2', {}, 0),
            (BV + '/?p=bad', {}, 0),
        ]:
            with self.subTest(path=path, changes=changes):
                fetch = self.detail(pic='https://fixture.invalid/cover.jpg', **changes)
                result, save = self.direct(path, fetch)
                save.assert_not_called()
                self.assertEqual(fetch.call_count, calls)
                self.assertEqual((result['status'], result['video_candidates']), ('fetch_error', []))
                self.assertEqual(result['warnings'][0]['reason'], 'invalid_response')
                self.assertIn('上传', result['user_message'])
                self.assertNotIn('PRIVATE', str(result))

    def test_direct_exact_part_saved_and_reused_without_new_detail(self):
        for target in (BV, 'av456789'):
            with self.subTest(target=target):
                fetch = self.detail(aid=456789, pages=[{'cid': 100}, {'cid': 222, 'duration': 14}])
                result, save = self.direct(target + '/?p=2', fetch)
                fetch.assert_called_once()
                save.assert_called_once()
                ref, candidate = save.call_args.args
                self.assertEqual(result['video_candidates'][0]['ref_id'], ref)
                self.assertEqual((ref, candidate['cid'], candidate['page_num'], candidate['duration_sec']),
                                 ('ref_bv_' + BV + '_p2', 222, 2, 14))
                self.record.update(candidate)
                self.preview.side_effect = None
                self.preview.return_value = Mock(spec=Path)
                self.preview.return_value.exists.return_value = True
                with patch.object(web, '_probe_reference_video', return_value={'duration_sec': 14}):
                    self.assertEqual(self.read(2, fetch)['status'], 'prepared')
                fetch.assert_called_once()
                self.assertEqual(self.preview.call_args.args[:2], (BV, 222))
                self.preview.reset_mock()

    def test_direct_refusal_and_optional_search_remain_distinct(self):
        with patch('shared.telemetry.event') as events:
            fetch = Mock(return_value=(412, {}, b'PRIVATE', ''))
            result, save = self.direct(BV + '/?p=2', fetch)
        fetch.assert_called_once()
        save.assert_not_called()
        self.assertEqual(result['status'], 'fetch_error')
        self.assertEqual(result['warnings'][0]['data'], {'http_status': 412})
        self.assertIn('412', result['user_message'])
        self.assertNotIn('PRIVATE', str((result, events.call_args_list)))
        fetch = self.detail(cid=0)
        self.assertEqual(web._fetch_bilibili_view_detail(BV, fetch, timeout=5)['cid'], 0)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[2], 5)

    def test_412_is_preserved_and_cancellation_propagates(self):
        with patch('shared.telemetry.event') as log:
            self.assertIn('412', self.reject(1, Mock(return_value=(412, {}, b'PRIVATE', '')), 1).message)
        log.assert_called_once()
        self.assertEqual(log.call_args.args, ('reference.detail_unavailable',))
        self.assertEqual(log.call_args.kwargs['status'], 412)
        self.assertEqual(log.call_args.kwargs['retry_limit'], 0)
        self.assertNotIn('PRIVATE', str(log.call_args))

        fetch = Mock(side_effect=Cancelled())
        with self.assertRaises(Cancelled):
            self.read(1, fetch)
        fetch.assert_called_once()
        self.preview.assert_not_called()
        self.frames.assert_not_called()


if __name__ == '__main__':
    unittest.main()
