"""Real local V6 compiler and disposable MySQL, without suppliers."""
import asyncio
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import check_direct_director as direct
from core.orchestrator import init_run_plan
from shared import business, db, run_state
from shared.objects import ObjectStore
from tools import Tools


class Materials(unittest.TestCase):
    for method in ('close_database','arrange','publish','tools','not_enqueued'):
        locals()[method] = getattr(direct.Director, method)

    def setUp(self):
        direct.Director.setUp(self)
        self.arrange('video')
        self.data = init_run_plan(blueprint_id='free_create',max_shots=1,_persist=False,resolution='480p',
                run_id='run',aspect_ratio='16:9',enable_audio=True,conversation_id=self.cid,
                generation_settings=self.data['generation_settings'],
                script_shots=[dict(duration_sec=4,visual_action='圆球滚动',dialogue='出发',dialogue_mode='spoken')])
        self.publish()
        self.target = self.data['video_shots'][0]['shot_id']
        self.calls = []

    def upload(self, name, source):
        path = self.root/name
        subprocess.run(['ffmpeg','-v','error','-threads','1','-filter_threads','1','-f','lavfi',
                        '-i',source,'-t','0.2','-threads','1',str(path)],timeout=10,check=True)
        async def receive():
            return {'type':'http.request','body':path.read_bytes(),'more_body':False}
        request = direct.main.Request({'type':'http','method':'POST','path':'/'},receive)
        with patch.object(ObjectStore,'attachments',return_value=self.store):
            result = asyncio.run(direct.main.upload(self.cid,request,name,uid=self.uid))
        return result['id']

    def compile(self, command, root, **kwargs):
        self.assertIn(command[0],('upload-add','plan-patch'))
        self.calls.append(command[0])
        return business.run_cli(command,root,**kwargs)

    def bind(self, ids, **kwargs):
        args = dict(stage='bind_uploads',run_id='run',payload=dict(asset_ids=ids,**kwargs))
        tools = self.tools()
        with patch.object(Tools,'cli',side_effect=self.compile):
            result = tools.call('plan_patch',args)
            self.assertNotIn('object_ref',str(result))
            self.assertEqual(result,tools.call('plan_patch',args))
        return run_state.read(tools.root/'runs/run/run_state.json')

    def test_explicit_voice_video_and_image_preserved(self):
        ids = [self.upload('original.png','color=blue:s=320x320:r=1'),
               self.upload('clip.mp4','color=blue:s=320x320:r=5'),
               self.upload('voice.wav','sine=frequency=1000')]
        state = self.bind(ids,shot_ids=[self.target],audio_role='voice')
        self.assertEqual(self.calls, ['upload-add']*3+['plan-patch'])
        shot = state['video_shots'][0]
        for path,name in ((shot['source_clip_local'],'clip.mp4'),(shot['ref_images'][0]['local_path'],'original.png'),
                         (shot['ref_audios'][0]['local_path'],'voice.wav')):
            self.assertEqual(Path(path).read_bytes(),(self.root/name).read_bytes())
        with self.assertRaisesRegex(ValueError,'素材'):
            self.tools().call('run_generation',dict(run_id='run',phase='batch',shot_ids=[self.target],dry_run=True))
        self.not_enqueued()

    def test_audio_requires_explicit_role(self):
        aid = self.upload('voice.wav','sine=frequency=1000')
        for kwargs in ({},dict(audio_role='x'),dict(audio_role='bgm',shot_ids=[self.target])):
            with self.assertRaisesRegex(ValueError,'音频|背景音乐'):
                self.bind([aid],**kwargs)
        self.data['video_shots'][0]['dialogue_mode'] = 'none'
        self.publish()
        with self.assertRaisesRegex(ValueError,'对白'):
            self.bind([aid],audio_role='voice')
        self.assertEqual(self.calls,[])
        state = self.bind([aid],audio_role='bgm')
        self.assertEqual(self.calls,['upload-add','plan-patch'])
        self.assertTrue(state['post_assembly']['aligned_audio_track']['upload_id'])
        self.assertFalse(state['video_shots'][0].get('ref_audios'))
        self.not_enqueued()

    def test_changed_asset_blocks_publication(self):
        aid = self.upload('voice.wav','sine=frequency=1000')
        original = self.compile
        def invalidate(command, root, **kwargs):
            result = original(command,root,**kwargs)
            if command[0] == 'plan-patch':
                with db.tx() as cur:
                    cur.execute('UPDATE assets SET is_deleted=1 WHERE conversation_id=%s AND id=%s',(self.cid,aid))
            return result
        self.compile = invalidate
        with self.assertRaisesRegex(ValueError,'附件'):
            self.bind([aid],audio_role='voice')
        self.not_enqueued()


if __name__ == '__main__':
    unittest.main()
