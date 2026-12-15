import sys
from pathlib import Path
import unittest


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'experiments/video-agent'))
from core.orchestrator import build_ui_view


class RunViewContract(unittest.TestCase):
    def test_online_workspace_index_can_mark_lazy_artifacts_available(self):
        state={'run_id':'run_contract','video_shots':[],'bound_characters':[{'pack_id':'char_x','canonical_name':'角色X',
               'selected_view_local':'/worker/cache/missing.png','selected_view_url':None}],
               'style_frames':[],'design_image_stage':[],'post_outputs':[],'phase':'PLAN','budget':{},'summary':{}}
        hidden=build_ui_view(state,lambda _:False)
        shown=build_ui_view(state,lambda value:value=='/worker/cache/missing.png')
        self.assertFalse(any(item.get('id')=='char:char_x' for item in hidden['artifacts']))
        self.assertTrue(any(item.get('id')=='char:char_x' for item in shown['artifacts']))

    def test_l0_summary_tracks_selected_take_and_bounds_untrusted_fields(self):
        from core.orchestrator import init_run_plan
        state = init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False)
        shot = state['video_shots'][0]
        shot.update(generated_local_path='clip.mp4', active_take_index=0, takes=[
            {'l0_tech_audit': {'tech_ok': True, 'semantic_reviewed': True,
                             'tech_blockers': [], 'tech_warnings': ['x'*400]*20, 'private': 'hidden'}},
            {'l0_tech_audit': {'tech_ok': 'true', 'tech_blockers': ['冻结'], 'tech_warnings': 'invalid'}}])
        for index, expected in [(0, True), (1, None)]:
            shot['active_take_index'] = index
            view = build_ui_view(state)
            summary = view['readable_shots'][0]['l0_tech_audit']
            self.assertIs(summary['tech_ok'], expected)
            self.assertFalse(summary['semantic_reviewed'])
            self.assertNotIn('private', summary)
            self.assertLessEqual(len(summary['tech_warnings']), 16)
            self.assertTrue(all(len(text) <= 280 for text in summary['tech_warnings']))
            artifact = next(row for row in view['artifacts'] if row['id'].startswith('shot:'))
            self.assertEqual(artifact['l0_tech_audit'], summary)
        shot['active_take_index'] = 99
        self.assertIsNone(build_ui_view(state)['readable_shots'][0]['l0_tech_audit'])


if __name__=='__main__':unittest.main()
