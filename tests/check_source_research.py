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


class SourceResearch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(research, RESEARCH_DIR=self.root, RESEARCH_CACHE_DIR=self.root,
                                        RESEARCH_IMAGES_INDEX=self.root / 'index.json'))

    def test_exact_long_original_beats_short_remix(self):
        title = "第一堂课完整版"
        query = "第一堂课 热梗 原视频"
        remix = {"bvid": "BV1111111111", "title": title + "剪辑", "duration_sec": 20}
        full = {"bvid": "BV2222222222", "title": title, "duration_sec": 255}
        with patch.object(research, "search_bilibili_videos", side_effect=[[remix], [full]]) as search,                 patch.object(research, "_fetch_bilibili_view_detail", side_effect=TimeoutError()),                 patch.object(research, "_parse_responses_output", return_value={
                    "parsed_json": {"canonical_title": title}, "answer_text": title, "sources": [],
                }):
            res = research._run_stage1_search_once(query, query, "bilibili", "", 1, Mock(), Mock())
        self.assertEqual([call.args[0] for call in search.call_args_list], ["第一堂课", title])
        self.assertEqual(res["bili_details"][0]["bvid"], full["bvid"])

    def test_grid_decomposition_has_no_audit_or_adaptation_instructions(self):
        grid = self.root / "grid.jpg"
        grid.touch()
        with patch.object(research, "_call_keyframe_grid_vlm", return_value={
            "shots": [{"title": "起立"}, {"title": "回答"}],
        }) as invoke:
            prompt = research._build_decomposition_prompt("上课", 15, 5, "老师好", [], [])
            research._default_vlm_decompose(None, grid, prompt, {"duration_sec": 15})
        self.assertNotIn("改编意图", prompt)
        self.assertTrue(all(not c.kwargs["audit"] for c in invoke.call_args_list))
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(invoke.call_args.args[1], prompt)
        with patch.object(research, "_call_keyframe_grid_vlm", side_effect=TimeoutError()) as invoke:
            with self.assertRaises(TimeoutError):
                research._default_vlm_decompose(None, grid, prompt, {"duration_sec": 15})
        self.assertEqual(invoke.call_count, 1, 'Unknown model outcome must not trigger a new request')

    def test_fifth_preview_is_rendered_in_real_bounded_ffmpeg_sheet(self):
        previews = []
        for n in range(5):
            path = self.root / f'{n}.png';path.write_bytes(png(20 + n * 40))
            previews.append({'ref_token': f'research_img:{n}', 'local_path': str(path)})
        result = research._finalize_preview_sheet({'preview_images': previews})
        sheet = Path(result['preview_sheet_path'])
        self.assertTrue(sheet.is_file())
        self.assertEqual([r['index'] for r in result['preview_images']], [1, 2, 3, 4, 5])
        info = probe_media(sheet)
        self.assertEqual(info['width'], 960)
        self.assertEqual(info['height'], 1110)
        self.assertFalse(list(self.root.glob('.preview_*')))
        with self.assertRaisesRegex(ValueError, '上限'):
            research._build_labeled_preview_sheet(previews * 2)

    def test_failed_refinement_preserves_originals_and_diagnostic(self):
        title = '第一堂课完整版'; query = '第一堂课 热梗 原视频'
        remix = {'bvid': 'BV1111111111', 'title': title + '剪辑', 'duration_sec': 20}
        with patch.object(research, 'search_bilibili_videos', side_effect=[[remix], TimeoutError('owned refinement')]), \
                patch.object(research, '_fetch_bilibili_view_detail', side_effect=TimeoutError()), \
                patch.object(research, '_parse_responses_output', return_value={
                    'parsed_json': {'canonical_title': title}, 'answer_text': title, 'sources': []}):
            result = observe(research._run_stage1_search_once)(query, query, 'bilibili', '', 1, Mock(), Mock())
        self.assertEqual(result['bili_details'][0]['bvid'], remix['bvid'])
        self.assertTrue(result['partial_result'])
        self.assertTrue(any(w['source'] == 'resolved_title_search' and w['reference'] for w in result['warnings']))


if __name__ == '__main__':unittest.main(verbosity=2)
