import sys
from pathlib import Path
import unittest


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'experiments/video-agent'))
from core.catalog import LocalCatalogProvider


class CatalogContract(unittest.TestCase):
    def test_milvus_documents_support_search_offset_and_detail(self):
        docs=[
          {'entity_type':'blueprint','id':'bp_gesture_control_dance','title':'手势控舞','aliases':['手指舞'],
           'tags':['竖屏'],'trigger_scenarios':['跟随手势跳舞'],'popularity_prior':.9,'_milvus_score':8.,
           'template_category':'纯视觉替换','source_video_mode':'带原片切片','sound_mode':'纯音乐后期贴回',
           'full_metadata':{'slots':[{'slot_id':'Slot_Dancer'}],'retrieval':{'tags':['竖屏']}}},
          {'entity_type':'character','id':'char_doubao','title':'豆包','aliases':['豆包娘'],'tags':[],
           'trigger_scenarios':[],'popularity_prior':.7,'_milvus_score':3.,'full_metadata':{'appearance_features':'白发少女'}},
        ]
        provider=LocalCatalogProvider(documents=docs)
        first=provider.search('手指舞',['blueprint','character'],{},top_k=1,offset=0)
        second=provider.search('手指舞',['blueprint','character'],{},top_k=1,offset=1)
        self.assertEqual(first['results'][0]['id'],'bp_gesture_control_dance')
        self.assertNotEqual(first['results'][0]['id'],second['results'][0]['id'])
        detail=provider.get('blueprint','bp_gesture_control_dance')
        self.assertEqual(detail['slots'][0]['slot_id'],'Slot_Dancer')

    def test_injected_editing_presets_do_not_read_local_library(self):
        preset={'entity_type':'editing_preset','id':'fast','title':'快剪','tags':['短视频'],
                'full_metadata':{'preset_id':'fast','name':'快剪','recommended_for':['短视频']}}
        self.assertEqual(LocalCatalogProvider(documents=[preset]).list_editing_presets('短视频')[0]['preset_id'],'fast')


if __name__=='__main__':unittest.main()
