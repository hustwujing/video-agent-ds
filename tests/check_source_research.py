"""Owned FFmpeg images and bounded search/vision response fixtures; no external requests."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import web_research as research
from core.media_ops import probe_media
from shared.discovery_diagnostics import observe
from test_v4_image_search import png
from scripts.real_machine_hooks import DirectToolEvidence


class SourceResearch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(research, RESEARCH_DIR=self.root, RESEARCH_CACHE_DIR=self.root,
                                        RESEARCH_IMAGES_INDEX=self.root / 'index.json'))
        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName,
                                           {'execution_id': self.root.name}))

    def track(self, function, *args, fault=None):
        def failure(error):
            if fault == 'vision_timeout' and isinstance(error, TimeoutError):
                return dict(error_code=fault, error_phase='reference_analysis', side_effect_state='unknown',
                            reason='controlled_model_timeout', data={'submit_count': 1})
            if fault == 'preview_limit' and isinstance(error, ValueError) and '上限' in str(error):
                return dict(error_code=fault, error_phase='input_validation', side_effect_state='none',
                            reason='preview_count_exceeded', data={'result_count': 0})
            raise error

        def summarize(result):
            if function.__name__ == '_default_vlm_decompose':
                return dict(result_category='analysis', result_count=len(result[0]['shots']))
            if function.__name__ == '_finalize_preview_sheet':
                return dict(result_category='preview', result_count=len(result['preview_images']))
            summary = dict(result_category='search', result_count=len(result['bili_details']))
            if fault == 'title_timeout':
                warnings = [w for w in result['warnings'] if w['source'] == 'resolved_title_search']
                self.assertEqual([w['count'] for w in warnings], [1])
                self.assertEqual(warnings[0]['code'], 'discovery_source_unavailable')
                summary.update(failure=dict(error_code=warnings[0]['code'], error_phase='reference_research',
                                            side_effect_state='none', reason='controlled_title_timeout'))
            return summary

        return self.evidence.call(function.__name__.lstrip('_'), lambda: function(*args), summarize,
                                  failure=failure, injection_point=fault)

    def verify(self, route, counts, expected, observed_ids, expected_ids):
        def calls():
            names = [c['name'] for c in self.evidence.calls]
            self.assertEqual(names, route)
            return dict(matched_count=len(names), expected_count=len(route))

        def duplicates():
            self.assertEqual(counts, expected)
            return dict(submit_count=sum(counts), expected_count=sum(expected))

        def identity():
            self.assertEqual(observed_ids, expected_ids)
            return dict(matched_count=len(observed_ids), expected_count=len(expected_ids))

        self.evidence.assertion('dedicated_tools_first', calls)
        self.evidence.assertion('no_duplicate_side_effects', duplicates)
        self.evidence.assertion('original_identity_preserved', identity)


    def test_exact_long_original_beats_short_remix(self):
        title = "第一堂课完整版"
        query = "第一堂课 热梗 原视频"
        remix = {"bvid": "BV1111111111", "title": title + "剪辑", "duration_sec": 20}
        full = {"bvid": "BV2222222222", "title": title, "duration_sec": 255}
        with patch.object(research, "search_bilibili_videos", side_effect=[[remix], [full]]) as search,                 patch.object(research, "_fetch_bilibili_view_detail", side_effect=TimeoutError()),                 patch.object(research, "_parse_responses_output", return_value={
                    "parsed_json": {"canonical_title": title}, "answer_text": title, "sources": [],
                }):
            res = self.track(research._run_stage1_search_once, query, query, "bilibili", "", 1, Mock(), Mock())
        self.assertEqual([call.args[0] for call in search.call_args_list], ["第一堂课", title])
        self.assertEqual(res["bili_details"][0]["bvid"], full["bvid"])
        self.verify(['run_stage1_search_once'], [search.call_count], [2],
                    [res['bili_details'][0]['bvid']], [full['bvid']])

    def test_grid_decomposition_has_no_audit_or_adaptation_instructions(self):
        grid = self.root / "grid.jpg"
        grid.touch()
        with patch.object(research, "_call_keyframe_grid_vlm", return_value={
            "shots": [{"title": "起立"}, {"title": "回答"}],
        }) as invoke:
            prompt = research._build_decomposition_prompt("上课", 15, 5, "老师好", [], [])
            self.track(research._default_vlm_decompose, None, grid, prompt, {"duration_sec": 15})
        first = invoke
        self.assertNotIn("改编意图", prompt)
        self.assertTrue(all(not c.kwargs["audit"] for c in invoke.call_args_list))
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(invoke.call_args.args[1], prompt)
        with patch.object(research, "_call_keyframe_grid_vlm", side_effect=TimeoutError()) as invoke:
            with self.assertRaises(TimeoutError):
                self.track(research._default_vlm_decompose, None, grid, prompt,
                           {"duration_sec": 15}, fault='vision_timeout')
        self.verify(['default_vlm_decompose'] * 2, [first.call_count, invoke.call_count], [1, 1],
                    [m.call_args.args[:2] for m in (first, invoke)], [(grid, prompt)] * 2)
        self.assertEqual(invoke.call_count, 1, 'Unknown model outcome must not trigger a new request')

    def test_fifth_preview_is_rendered_in_real_bounded_ffmpeg_sheet(self):
        previews = []
        for n in range(5):
            path = self.root / f'{n}.png';path.write_bytes(png(20 + n * 40))
            previews.append({'ref_token': f'research_img:{n}', 'local_path': str(path)})
        result = self.track(research._finalize_preview_sheet, {'preview_images': previews})
        sheet = Path(result['preview_sheet_path'])
        self.assertTrue(sheet.is_file())
        self.assertEqual([r['index'] for r in result['preview_images']], [1, 2, 3, 4, 5])
        info = probe_media(sheet)
        self.assertEqual(info['width'], 960)
        self.assertEqual(info['height'], 1110)
        self.assertFalse(list(self.root.glob('.preview_*')))
        with self.assertRaisesRegex(ValueError, '上限'):
            self.track(research._build_labeled_preview_sheet, previews * 2, fault='preview_limit')
        self.verify(['finalize_preview_sheet', 'build_labeled_preview_sheet'], [len(list(self.root.rglob('*.jpg')))], [1],
                    [r['ref_token'] for r in result['preview_images']], [f'research_img:{i}' for i in range(5)])

    def test_failed_refinement_preserves_originals_and_diagnostic(self):
        title = '第一堂课完整版'; query = '第一堂课 热梗 原视频'
        remix = {'bvid': 'BV1111111111', 'title': title + '剪辑', 'duration_sec': 20}
        with patch.object(research, 'search_bilibili_videos', side_effect=[[remix], TimeoutError('owned refinement')]) as search, \
                patch.object(research, '_fetch_bilibili_view_detail', side_effect=TimeoutError()), \
                patch.object(research, '_parse_responses_output', return_value={
                    'parsed_json': {'canonical_title': title}, 'answer_text': title, 'sources': []}):
            result = self.track(observe(research._run_stage1_search_once), query, query, 'bilibili', '', 1,
                                Mock(), Mock(), fault='title_timeout')
        self.verify(['run_stage1_search_once'], [search.call_count], [2],
                    [result['bili_details'][0]['bvid']], [remix['bvid']])
        self.assertEqual(result['bili_details'][0]['bvid'], remix['bvid'])
        self.assertTrue(result['partial_result'])
        self.assertTrue(any(w['source'] == 'resolved_title_search' and w['reference'] for w in result['warnings']))


if __name__ == '__main__':unittest.main(verbosity=2)
