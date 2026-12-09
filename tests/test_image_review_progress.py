"""Image ordinals come from actual reads and owner-validated batch references."""
from contextlib import contextmanager
from pathlib import Path
import sys,tempfile,unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from tools import Tools
from shared.settings import DATA


@contextmanager
def tx():yield object()


class Store:
    def __init__(self):self.downloads=0
    def get(self,ref,path):self.downloads+=1;path.write_bytes(b'image')


class Review(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=DATA/'tmp');self.addCleanup(self.temp.cleanup)
        self.store=Store();self.tools=Tools({'id':'conversation','lease':'lease'},{'id':'turn'},Path(self.temp.name),store=self.store)
        self.manifest={f'images/ref_img_{n:02d}_v1.png':{'sha256':f'hash{n}','size':5} for n in range(1,6)}
        self.events=[];self.calls=0
        def recognize(path,question,progress,request_id):
            self.calls+=1
            progress('waiting_response',vision_request_id=request_id)
            progress('inference',vision_request_id=request_id,phase_evidence='reasoning_delta')
            progress('completed',vision_request_id=request_id)
            return 'result'
        patches=[patch('tools.db.tx',tx),patch('tools.turns.assert_running'),patch('tools.db.fence',return_value={'workspace':self.manifest}),
                 patch('tools.db.event',side_effect=lambda cur,cid,kind,payload,tid:self.events.append(payload)),
                 patch('tools.parse',side_effect=lambda source,*args,**kwargs:source),patch('tools.recognize',side_effect=recognize),patch('tools.obs.event')]
        for item in patches:item.start();self.addCleanup(item.stop)

    def test_five_declared_images_show_verified_total_and_distinct_ids(self):
        batch=[{'path':name} for name in self.manifest]
        for index,entry in enumerate(batch,1):
            self.tools.call('read_file',{**entry,**({'image_batch':batch} if index==1 else {})})
            phases=[row for row in self.events if row.get('image_index')==index]
            self.assertTrue(phases)
            self.assertTrue(all(row['image_total']==5 and row['message'].startswith(f'第{index}/5张 · ') for row in phases))
            self.assertEqual(phases[-1]['images_completed'],index)
            self.assertIn('参考图'+str(index),next(row['message'] for row in phases if row['phase']=='inference'))
        groups={row['file_read_id'] for row in self.events if row.get('file_read_id')}
        self.assertEqual(len(groups),5);self.assertEqual(self.calls,5)
        self.assertEqual(len({row['image_batch_id'] for row in self.events if row.get('image_batch_id')}),1)

    def test_unknown_total_is_never_invented_and_review_is_turn_scoped(self):
        for name in list(self.manifest)[:2]:self.tools.call('read_file',{'path':name})
        completed=[row for row in self.events if row.get('phase')=='completed']
        self.assertEqual([row['image_index'] for row in completed],[1,2])
        self.assertTrue(all(row['image_total'] is None for row in completed))
        self.assertTrue(all('/' not in row['message'].split(' · ')[0] for row in completed))

    def test_batch_references_must_exist_and_be_images(self):
        name=next(iter(self.manifest))
        with self.assertRaises(ValueError):self.tools.call('read_file',{'path':name,'image_batch':[{'path':'other-conversation.png'}]})
        self.manifest['notes.txt']={'sha256':'text','size':3}
        with self.assertRaises(ValueError):self.tools.call('read_file',{'path':name,'image_batch':[{'path':'notes.txt'}]})
        self.assertEqual(self.store.downloads,0)

    def test_reference_aliases_do_not_inflate_total_and_completed_batch_expires(self):
        name=next(iter(self.manifest));self.manifest['alias.png']=self.manifest[name]
        self.tools.call('read_file',{'path':name,'image_batch':[{'path':name},{'path':'alias.png'}]})
        complete=[row for row in self.events if row.get('phase')=='completed'][-1]
        self.assertEqual(complete['image_total'],1)
        self.tools.call('read_file',{'path':name})
        complete=[row for row in self.events if row.get('phase')=='completed'][-1]
        self.assertIsNone(complete['image_total'])

    def test_combined_shots_are_named_in_full(self):
        self.tools.read_attachment('qc_sheet_shot_02_shot_03_shot_07.jpg','image/jpeg',{'sha256':'qc','size':5},0)
        self.assertTrue(any('第2、3、7镜画面' in row['message'] for row in self.events))


if __name__=='__main__':unittest.main()
