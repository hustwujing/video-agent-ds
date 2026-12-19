"""Local concurrency/fault evidence; injected upstreams are not real cloud tests."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
import sys
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import web_research as web, image_search as images
from core.search_runtime import SearchPool
from shared.errors import Cancelled, Failure, OperationError
from shared import discovery_diagnostics as diagnostics


class SearchMigration(unittest.TestCase):
    def test_context_and_nested_thread_bound(self):
        context = ContextVar('case_context', default='missing')
        context.set('original')
        barrier = Barrier(2)
        active = 0
        maximum = 0
        lock = Lock()
        def outer(_):
            barrier.wait(timeout=3)
            def inner(_):
                nonlocal active, maximum
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                try:
                    return context.get()
                finally:
                    with lock:
                        active -= 1
            with SearchPool(max_workers=8) as nested:
                return list(nested.map(inner, range(4)))
        with SearchPool(max_workers=8) as pool:
            results = list(pool.map(outer, range(2)))
        self.assertEqual(results, [['original'] * 4] * 2)
        self.assertLessEqual(maximum, 2)

    def test_original_sibling_drains_on_primary_failure(self):
        accepted, release, drained = Event(), Event(), Event()
        def sibling():
            accepted.set()
            self.assertTrue(release.wait(3))
            drained.set()
        def failed():
            self.assertTrue(accepted.wait(3))
            release.set()
            raise OperationError(Failure('unknown', 'unknown', 'submission', side_effect_state='unknown'))
        with self.assertRaises(OperationError):
            with SearchPool() as pool:
                pool.submit(sibling)
                pool.submit(failed).result()
        self.assertTrue(drained.is_set())

    def test_unknown_model_does_not_launch_fallback(self):
        error = OperationError(Failure('unknown', 'unknown', 'submission', side_effect_state='unknown'))
        with patch.object(web, 'search_bilibili_videos', return_value=[]), \
             patch.object(web, '_relink_local_catalog', return_value=None), \
             patch.object(web, '_default_responses_call', side_effect=error) as send:
            with self.assertRaises(OperationError) as raised:
                web.discover_reference('测试标题', scope='bilibili')
        self.assertIs(raised.exception, error)
        self.assertEqual(send.call_count, 1)

    def test_cancelled_prerequisite_does_not_start_followup(self):
        result = {'canonical_title':'', 'original_audio':'', 'aliases':[], 'bili_details':[], 'summary':''}
        with patch.object(web, '_run_stage1_search_once', return_value=result) as run, \
             patch.object(web, '_relink_local_catalog', return_value=None), \
             patch.object(web, 'check_wave', side_effect=Cancelled()):
            with self.assertRaises(Cancelled):
                web.discover_reference('测试标题', scope='bilibili', responses_invoker=lambda _: {})
        self.assertEqual(run.call_count, 1)

    def test_image_followups_stop_on_cancellation(self):
        crawler = images.crawler
        for search in (crawler.search_bing_images, crawler.search_moegirl_images):
            requests = []
            def empty(url, headers, timeout, maximum):
                requests.append(url)
                return 200, {}, b'{"query":{"pages":{}}}' if 'moegirl' in url else b'', url
            with self.subTest(search=search.__name__), patch.object(crawler, 'check_wave',
                                                                    side_effect=[None, Cancelled()]):
                with self.assertRaises(Cancelled):
                    search('青鸟', http_fetcher=empty)
                self.assertEqual(len(requests), 1)

    def test_optional_filter_budget_only_downgrades_explicit_exhaustion(self):
        rows = [{'image_url':'https://example.org/img.png'}]
        for code in ('discovery_model_budget', 'discovery_timeout', 'discovery_model_unknown'):
            def screen(query, numbered):
                raise OperationError(Failure(code, 'screening', 'reference_research'))
            with self.subTest(code=code):
                if code == 'discovery_model_budget':
                    self.assertEqual(images._filter_images('青鸟',rows,screen), (rows,False))
                else:
                    with self.assertRaises(OperationError) as caught:
                        images._filter_images('青鸟',rows,screen)
                    self.assertEqual(caught.exception.failure.code, code)

    def test_diagnostics_cross_worker_context(self):
        @diagnostics.observe
        def run():
            images._parallel([1], lambda _: (_ for _ in ()).throw(ValueError('fixture reason')))
            return {}
        with patch.object(diagnostics, '_evidence', return_value={'reference':'fixture'}):
            result = run()
        self.assertEqual(result['warning_count'], 1)
        self.assertEqual(result['warnings'][0]['phase'], 'reference_research')
        self.assertIn('side_effect_state', result['warnings'][0])

    def test_full_timeline_four_segment_bound(self):
        windows = web._plan_video_segments(210)
        self.assertEqual(len(windows), 4)
        self.assertEqual(windows[0][0], 0)
        self.assertEqual(windows[-1][1], 210)
        for previous, following in zip(windows, windows[1:]):
            self.assertEqual(previous[1], following[0])

    def test_analysis_unknown_is_single_submit(self):
        error = OperationError(Failure('unknown', 'unknown', 'submission', side_effect_state='unknown'))
        with patch.object(web, '_call_keyframe_grid_vlm', side_effect=error) as send:
            with self.assertRaises(OperationError):
                web._decompose_single_clip(None, Path(__file__), 'prompt', {})
        self.assertEqual(send.call_count, 1)

    def test_reused_direct_candidates_avoid_provider_refetch(self):
        with patch.object(images.BingImageProvider, 'search', side_effect=AssertionError('repeat search')), \
             patch.object(images.So360ImageProvider, 'search', side_effect=AssertionError('repeat search')), \
             patch.object(images.BWikiImageProvider, 'search', side_effect=AssertionError('repeat search')):
            result = images.search_images('测试', prefetched_candidates=[], prefetched_query='测试',
                                          enable_site_guided=False, enable_vlm_filter=False, build_preview=False)
        self.assertEqual(result['images'], [])

    def test_asr_failure_visible_and_cancel_not_swallowed(self):
        observed = {'shots': [{'start_sec':0, 'end_sec':3, 'action':'挥手'}]}
        original = {'code':'asr_model_missing','phase':'reference_asr','retryable':False,'side_effect_state':'none'}
        with patch.object(web, 'get_upload', return_value={'kind':'video','local_path':__file__,'upload_id':'fixture'}), \
             patch.object(web, 'load_shared_assets', return_value={}), \
             patch.object(web, '_probe_reference_video', return_value={'has_audio':True,'duration_sec':3}), \
             patch.object(web, 'extract_run_style_frame', return_value=None), \
             patch.object(web, '_normalize_analysis_output', return_value={'shots':[dict(observed['shots'][0])]}), \
             patch.object(web, '_compact_analysis_brief', return_value={}), \
             patch.object(web, '_save_research_record'):
            result = web.analyze_confirmed_reference('upload:fixture', user_confirmed=True,
                asr_runner=lambda _: {'ok':False,'error':original}, vlm_analyzer=lambda *args: (observed, 'fixture'))
            self.assertEqual(result['asr_error'], original)
            with self.assertRaises(Cancelled):
                web.analyze_confirmed_reference('upload:fixture', user_confirmed=True,
                    asr_runner=lambda _: (_ for _ in ()).throw(Cancelled()),
                    vlm_analyzer=lambda *args: self.fail('dependent model started'))

    def test_real_ffmpeg_segment_preserves_expected_window(self):
        import subprocess
        import tempfile
        root = Path(__file__).resolve().parents[1] / '.data/source-migration/tmp'
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as folder:
            source = Path(folder) / 'input.mp4'
            subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',
                            'testsrc2=size=320x180:rate=8:duration=4',
                            '-c:v','libx264','-threads','1',str(source)], check=True,timeout=20)
            result = web._slice_compact_video_segment(source, Path(folder)/'segment.mp4',1,3)
            meta = web._probe_reference_video(result)
            self.assertAlmostEqual(meta['duration_sec'], 2, delta=0.1)
            self.assertEqual(meta['fps'],2)
            self.assertEqual(meta['width'],320)


if __name__ == '__main__':
    unittest.main(verbosity=2)
