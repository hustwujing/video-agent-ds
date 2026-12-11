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


if __name__=='__main__':unittest.main()
