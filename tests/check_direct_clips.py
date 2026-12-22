"""End-to-end V6 reference clips. Disposable local MySQL and synthetic media only."""
import asyncio
import base64
import hashlib
import json
import os
import subprocess
import unittest
from unittest.mock import patch

import check_direct_director as director
from api import main
from core.orchestrator import init_run_plan
from shared import db, direct_channel, generation_settings
from shared.errors import OperationError
from shared.objects import ObjectStore
from test_direct_media_adapters import fake, URL
from test_direct_offers import make_offers
from test_direct_outputs import response


class Clips(unittest.TestCase):
    for method in ('close_database','arrange','publish','tools','approve','enqueue','claim','step','inspect',
                   'resources','finish','delivered','not_enqueued'):
        locals()[method] = getattr(director.Director, method)

    def setUp(self):
        self.assertIn(os.getenv('XIAOBAI_DB_HOST','127.0.0.1'), ('127.0.0.1','localhost','::1'))
        director.Director.setUp(self)
        self.arrange('video')

    def generate_file(self, name, *args):
        path = self.root/name
        subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-filter_threads','1',
                        *args,'-threads','1',str(path)], timeout=10, check=True)
        return path.read_bytes()

    def upload(self, name, raw):
        async def receive():
            return {'type':'http.request','body':raw,'more_body':False}
        request = main.Request({'type':'http','method':'POST','path':'/'},receive)
        with patch.object(ObjectStore,'attachments',return_value=self.store):
            item = asyncio.run(main.upload(self.cid,request,name,uid=self.uid))
        return item['id']

    def bind(self, route, *, rate=None):
        self.is_ark = route == 'ark-video'
        self.seconds = 4 if self.is_ark else 2
        self.units = self.seconds * 10_000
        self.kind = 'image' if self.is_ark else 'video'
        self.model = 'sed2' if self.is_ark else 'happywan'
        self.sale = make_offers('ark-image',route)
        self.routes = {access.route.ref:access.route for access in self.sale.access}
        self.enterContext(patch.object(direct_channel,'current',return_value=self.sale))
        self.enterContext(patch.dict(os.environ, XIAOBAI_VIDEO_MODEL=self.model,XIAOBAI_VIDEO_ALLOWED_MODELS=self.model))
        with db.tx() as cur:
            settings = generation_settings.resolve(cur,dict(id=self.cid,owner_id=self.uid))
        self.data = init_run_plan(blueprint_id='free_create',max_shots=1,_persist=False,resolution='480p',
            run_id='run',aspect_ratio='16:9',conversation_id=self.cid,generation_settings=settings,
            script_shots=[dict(duration_sec=self.seconds,visual_action='蓝色圆球滚动',dialogue_mode='none',enable_audio=True)])
        self.publish()
        self.target = self.data['video_shots'][0]['shot_id']
        self.selection['shot_ids'] = [self.target]
        visual = 'original.png' if self.is_ark else 'original.mp4'
        opts = ['-frames:v','1'] if self.is_ark else ['-t','2','-c:v','libx264']
        self.visual = self.generate_file(visual,'-f','lavfi','-i','color=blue:s=864x496:r=24',*opts)
        rate = rate or (24000 if self.is_ark else 48000)
        self.audio = self.generate_file('sound.wav','-f','lavfi','-i',f'sine=frequency=440:sample_rate={rate}',
                                        '-t','2','-ac','1','-c:a','pcm_s16le')
        self.visual_id = self.upload(visual,self.visual)
        self.audio_id = self.upload('sound.wav',self.audio)
        payload = {'shot_ids':[self.target],self.kind+'_reference_asset_id':self.visual_id,
                   'audio_reference_asset_id':self.audio_id}
        selected = self.tools().call('plan_patch',dict(run_id='run',stage='bind_uploads',payload=payload))
        self.assertEqual(selected['reference_visual'],self.kind)
        self.assertTrue(selected['reference_audio'])

    def reserve(self):
        preview = self.tools().call('run_generation',dict(self.selection,dry_run=True))
        self.assertEqual(preview['model'], self.model)
        self.assertEqual(preview['estimated_credits'],f'{self.seconds}.0000')
        item, = preview['items']
        self.assertIs(item['enable_audio'], True)
        self.assertEqual(item['references'],[dict(kind=self.kind,asset_id=self.visual_id),
                                             dict(kind='audio',asset_id=self.audio_id)])
        self.assertNotIn('object_ref',str(preview))
        self.assertNotIn('sha256',str(preview))
        self.not_enqueued()
        self.approve()
        self.enqueue(self.units,originals=2)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(self.jid,))
            payload = db.encode(db.decode(cur.fetchone()['payload']))
        self.assertIn(self.visual_id,payload)
        self.assertIn(self.audio_id,payload)
        self.assertNotIn('object_ref',payload)
        self.assertNotIn('base64,',payload)

    def output(self):
        size,rate = ('864x496',32000) if self.is_ark else ('854x480',48000)
        return self.generate_file('delivery.mp4','-f','lavfi','-i',f'color=red:s={size}:r=24',
                                  '-f','lavfi','-i',f'sine=frequency=660:sample_rate={rate}',
                                  '-t',str(self.seconds),'-c:v','libx264','-c:a','aac','-ac','2')

    def accepted(self):
        receipt = dict(id='original') if self.is_ark else dict(output=dict(task_id='original',task_status='PENDING'))
        self.transport = fake(receipt)
        self.step()
        self.transport.send.assert_awaited_once()
        request = self.transport.send.await_args.args[1]
        self.assertEqual(request.method,'POST')
        params = json.loads(request.body)
        self.assertNotIn(self.audio_id,str(params))
        self.assertNotIn(self.visual_id,str(params))
        if self.is_ark:
            self.assertTrue(params['generate_audio'])
            _,image,sound = params['content']
            self.assertEqual((image['role'],sound['role']),('reference_image','reference_audio'))
            urls = (image['image_url']['url'],sound['audio_url']['url'])
        else:
            self.assertTrue(params['parameters']['audio'])
            video,sound = params['input']['media']
            self.assertEqual((video['type'],sound['type']),('reference_video','reference_audio'))
            urls = (video['url'],sound['url'])
        for url,blob in zip(urls,(self.visual,self.audio),strict=True):
            submitted = base64.b64decode(url.split(',',1)[1],validate=True)
            self.assertEqual(hashlib.sha256(submitted).digest(),hashlib.sha256(blob).digest())
        self.assertEqual(self.inspect(),('running',2,100_000-self.units,self.units))
        with db.tx() as cur:
            cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2',(self.jid,))
            self.assertEqual(list(cur.fetchall()),[dict(task_id='original',state='accepted')])

    def delete_sources(self):
        with db.tx() as cur:
            cur.execute('UPDATE assets SET is_deleted=1 WHERE conversation_id=%s AND id IN (%s,%s)',
                        (self.cid,self.visual_id,self.audio_id))
            self.assertEqual(cur.rowcount,2)

    def recover(self):
        self.delete_sources()
        outcome = (dict(id='original',status='succeeded',content=dict(video_url=URL)) if self.is_ark
                   else dict(output=dict(task_id='original',task_status='SUCCEEDED',video_url=URL)))
        self.transport = fake(outcome)
        raw = self.output()
        response(self.download,raw,'video/mp4')
        with patch('shared.direct_inputs.InputScope.async_load',side_effect=AssertionError('input reread')) as load:
            self.delivered(self.units,raw,'video/mp4')
            load.assert_not_awaited()
        self.transport.send.assert_awaited_once()
        request = self.transport.send.await_args.args[1]
        path = '/contents/generations/tasks/original' if self.is_ark else '/tasks/original'
        self.assertEqual((request.method,request.path,request.body),('GET',path,None))

    def test_ark_image_sound(self):
        self.bind('ark-video')
        self.reserve()
        self.accepted()
        self.recover()

    def test_happywan_video_sound(self):
        self.bind('happywan')
        self.reserve()
        self.accepted()
        self.recover()

    def test_changed_original_releases_without_send(self):
        self.bind('happywan')
        self.reserve()
        with db.tx() as cur:
            cur.execute("""UPDATE assets SET object_ref=JSON_SET(object_ref,'$.sha256',%s)
                           WHERE conversation_id=%s AND id=%s""",('e'*64,self.cid,self.audio_id))
            self.assertEqual(cur.rowcount,1)
        self.transport = fake({})
        self.step()
        self.assertEqual(self.finish(),('failed',2,100_000,0))
        self.transport.send.assert_not_awaited()
        self.download.assert_not_awaited()
        with db.tx() as cur:
            cur.execute('SELECT pk_id FROM provider_attempts WHERE job_id=%s LIMIT 1',(self.jid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertEqual(result['error']['code'],'direct_input_unavailable')
            self.assertNotIn(self.audio_id,str(result))
            cur.execute('SELECT kind,units FROM credit_transactions WHERE owner_id=%s AND order_key=%s ORDER BY id LIMIT 3',
                        (self.uid,'direct.'+self.aid))
            self.assertEqual([(r['kind'],r['units']) for r in cur.fetchall()],[('freeze',self.units),('release',self.units)])

    def test_wrong_sample_rate(self):
        self.bind('ark-video',rate=48000)
        with self.assertRaises(OperationError) as failed:
            self.tools().call('request_approval',dict(self.selection,summary='有声参考'))
        self.assertEqual(failed.exception.failure.code,'direct_input_format')
        with db.tx() as cur:
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())
        self.not_enqueued()


if __name__ == '__main__':
    unittest.main()
