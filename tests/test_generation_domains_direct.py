"""Generation canary rehearsal with disposable SQL/Redis, real compiler and controlled media."""
import asyncio
import io
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_direct_director as fixtures
import check_priority_dispatch as priority
import direct_dispatch
import owned_case_cleanup
import run_real_generation_domains as domains
import run_real_material_shoot as shoot
from generation_domain_capture import verified_jobs
from generation_domain_direct import stages
from scripts.real_machine_acceptance import ProcessCollector
from shared import conversation_deletion, db, direct_channel, telemetry
from shared.direct_media import Response
from shared.errors import OperationError
from shared.objects import ObjectStore
from test_direct_media_adapters import fake, URL
from test_direct_offers import make_offers
from test_direct_outputs import generated, response


class DirectDomains(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        priority.PriorityDispatch.setUpClass.__func__(cls)
        cls.redis_url = cls.url

    restore_environment = classmethod(priority.PriorityDispatch.restore_environment.__func__)
    close_database = fixtures.Director.close_database
    claim = fixtures.Director.claim
    resources = fixtures.Director.resources

    def setUp(self):
        fixtures.Director.setUp(self)
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET='', XIAOBAI_LIBRARY_SYNC_ENABLED='0',
                                     XIAOBAI_IMAGE_MODEL='seedream-5.0-pro', XIAOBAI_VIDEO_MODEL='sed2',
                                     XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro', XIAOBAI_VIDEO_ALLOWED_MODELS='sed2'))
        self.root = Path(self.enterContext(TemporaryDirectory(dir=fixtures.ROOT/'.data')))
        self.store = ObjectStore()
        self.assertFalse(self.store.bucket)
        self.store.local = self.root/'objects'
        self.sale = make_offers()
        self.routes = {access.route.ref:access.route for access in self.sale.access}
        self.enterContext(patch.object(direct_channel,'current',return_value=self.sale))
        self.enterContext(patch.object(domains, 'ObjectStore', return_value=self.store))
        self.enterContext(patch.object(shoot, 'ObjectStore', return_value=self.store))
        self.enterContext(patch.object(domains, 'select_items', return_value=[]))
        self.enterContext(patch.object(domains,'wait_job',side_effect=self.execute))
        self.download = self.enterContext(patch('shared.direct_outputs.download'))
        telemetry.configure()
        self.log = io.StringIO()
        handler = logging.StreamHandler(self.log)
        telemetry.log.addHandler(handler)
        self.addCleanup(telemetry.log.removeHandler, handler)

    def start(self, name):
        flow = domains.Canary(name,self.root/(name+'.json'),max_credits=20)
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS db')
            self.assertEqual(cur.fetchone()['db'],self.name)
        # The grant guard applies only to this owned account. No paid entry
        # point or deployed runtime is loaded in this rehearsal.
        with patch.dict(os.environ,XIAOBAI_RUN_PAID_MATERIAL_SHOOT='1'):
            flow.start()
        return flow

    def execute(self, jid, timeout):
        self.jid = jid
        if self.phase == 'batch':
            task = 'fixture-'+jid
            self.transport = fake({})
            self.transport.send.side_effect = [
                Response(200,json.dumps(body).encode()) for body in
                (dict(id=task), dict(id=task,status='succeeded',content=dict(video_url=URL)))]
            response(self.download, generated('mp4','864x496',frames=97),'video/mp4')
        else:
            self.transport = fake(dict(data=[dict(url=URL,size='2048x2048',output_format='jpeg')]))
            response(self.download, generated('mjpeg','2048x2048'))
        for _ in range(6):
            job = self.claim()
            self.assertEqual(job['id'],jid)
            asyncio.run(direct_dispatch.execute(job,self))
            with db.tx() as cur:
                cur.execute('SELECT status FROM media_jobs WHERE id=%s',(jid,))
                if cur.fetchone()['status'] in {'completed','failed','cancelled'}:
                    self.assertEqual(self.transport.send.await_count,2 if self.phase=='batch' else 1)
                    return shoot.wait_job(jid,min(timeout,3))
        self.fail('Original direct job did not finish')

    def exercise(self, name):
        flow = self.start(name)
        flow.compile()
        for role, phase in stages(name):
            self.phase = 'batch' if role == 'video' else 'design'
            flow.generate(role,phase,max_credits=flow.remaining_credits())
        jobs = flow.report['jobs']
        self.assertEqual([j['take_version'] for j in jobs], [1,2] if name.endswith('_repair') else [1])
        collector = ProcessCollector()
        collector.add_source('media')
        collector.feed('media',self.log.getvalue().encode())
        collector.finish_source('media')
        self.assertTrue(verified_jobs(jobs,collector.observations,flow.case['cid']))
        wait = owned_case_cleanup.wait_done
        def drain(case, **kwargs):
            for _ in range(80):
                if not conversation_deletion.process_one():
                    break
            return wait(case,timeout=1)
        with patch.object(owned_case_cleanup,'wait_done',side_effect=drain):
            flow.finish()
        self.assertTrue(flow.report['cleanup_complete'])

    def test_image(self):
        self.exercise('image')

    def test_video(self):
        self.exercise('video')

    def test_image_repair(self):
        self.exercise('image_repair')

    def test_video_repair(self):
        self.exercise('video_repair')

    def test_unavailable_before_first_order(self):
        for name in ('image_then_video','image_parallel_chain','native_bgm','native_subtitles',
                     'retimed_video','duration_audio'):
            with self.subTest(name=name):
                flow = self.start(name)
                with self.assertRaises((ValueError,OperationError)) as blocked:
                    flow.compile()
                reason = {
                    'image_then_video':'参考素材或接续关系', 'image_parallel_chain':'参考素材或接续关系',
                    'native_bgm':'指定对白、配音或原生配乐', 'native_subtitles':'指定对白、配音或原生配乐',
                    'retimed_video':'时长（秒）尚无匹配的实测记录', 'duration_audio':'镜头时长超出所选模型能力',
                }[name]
                self.assertIn(reason,str(blocked.exception))
                self.assertFalse(flow.report['jobs'])
        with db.tx() as cur:
            for table in ('media_jobs','credit_orders','approvals','provider_attempts'):
                cur.execute('SELECT 1 FROM '+table+' LIMIT 1')
                self.assertIsNone(cur.fetchone())
        self.download.assert_not_awaited()
