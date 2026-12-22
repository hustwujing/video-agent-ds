"""Pinned package, SQL, real probe and uploader, exact bytes and durable event."""
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

import check_real_machine_expansion as lab
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, interactions, library_paths, materials, objects, turns
import check_post_audio_expectation as fixture


class OriginalDelivery(lab.PriorityQueueCases):
    def setUp(self):
        self.scene = fixture.PostAudioExpectation()
        self.scene.setUp()
        self.addCleanup(self.scene.doCleanups)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=lab.ROOT/'.data')))
        self.addCleanup(setattr, objects, 'DATA', objects.DATA)
        objects.DATA = self.folder
        os.environ.update(XIAOBAI_LIBRARY_CACHE_ROOT=str(self.folder/'materials'),
                          XIAOBAI_TEMPLATE_ORIGINAL_ENABLED='1', XIAOBAI_LIBRARY_SYNC_ENABLED='1',
                          XIAOBAI_BOS_BUCKET='')
        self.uid, self.cid, _, _ = self.conversation()
        with db.tx() as cur:
            db.enqueue(cur, self.cid, db.ident(), 'user', {'text':'请看海浪'})
        self.conversation_row, self.turn = turns.claim()
        self.assertEqual(self.conversation_row['id'],self.cid)
        self.tid, self.lease = self.turn['id'], self.conversation_row['lease']
        self.key = 'water_' + db.ident()[:12]
        self.video = self.scene.clip.read_bytes()
        self.publish(self.video)
        from tools import Tools
        view = self.enterContext(library_paths.pinned_task('turn', self.tid, self.cid))
        self.tools = Tools({'id':self.cid, 'lease':self.lease}, {'id':self.tid, 'source':'user'},
                           self.folder, library_root=view)
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,
            {'conversation_id':self.cid, 'turn_id':self.tid}))

    def publish(self, video):
        filename = 'showcase/tide.mov'
        manifest = dict(blueprint_id=self.key, schema_version='template.blueprint/v3',
                        reference_assets={'preview_demo': {'demo_video_path':filename}})
        archive = self.folder/'demo.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('files/manifest.json', json.dumps(manifest))
            z.writestr('files/'+filename, video)
        descriptor = dict(kind='blueprint', slug=self.key+'_folder', entity_id=self.key, title='潮汐',
            metadata=manifest, readiness='ready', file_count=2, size_bytes=archive.stat().st_size,
            file_index=[], tags=[], description='', package_ref=objects.ObjectStore().put(archive))
        materials.publish_item(descriptor, self.uid)

    def call(self, operation, **args):
        return self.trace.call(operation, lambda:self.tools.call(operation,args),
            lambda result:dict(result_count=1, result_category=operation))

    def test_card_confirmation_is_fenced_and_direct(self):
        import template_original
        from tools import Tools
        self.call('catalog_get',type='blueprint',id=self.key)
        card = self.call('ask_user',gate_type='clarify_choice', title='如何处理海浪',
                         original_blueprint_id=self.key, options=[dict(id='paint',label='改画风')])
        self.assertEqual(len(card['options']),2)
        self.assertEqual(turns.finish(self.conversation_row,self.turn),'completed')
        request = dict(request_id=db.ident(),revision=card['revision'],action='select',
                       selected_ids=[card['options'][-1]['id']])

        def respond():
            with db.tx() as cur:
                return interactions.respond(cur,self.cid,self.uid,card['id'],request)

        os.environ['XIAOBAI_TEMPLATE_ORIGINAL_ENABLED']='0'
        with self.assertRaisesRegex(ValueError,'已关闭'):
            respond()
        os.environ['XIAOBAI_TEMPLATE_ORIGINAL_ENABLED']='1'
        result = respond()
        self.assertEqual(respond(),result)
        conversation, turn = turns.claim()
        self.assertEqual(turn['id'],result['turn_id'])
        with library_paths.pinned_task('turn',turn['id'],self.cid) as view:
            worker = Tools(conversation,turn,self.folder,library_root=view)
            worker.request = db.decode(turn['payload'])
            key = template_original.selected_original(worker.request)
            self.assertEqual(key,self.key)
            delivered = self.trace.call('original_selection',lambda:template_original.fulfill_selection(worker,key),
                lambda receipt:dict(result_count=int(receipt['delivered']),result_category='original_selection'))
            self.assertTrue(worker.should_yield())
        self.assertEqual(turns.finish(conversation,turn),'completed')
        self.verify(delivered,['catalog_get','ask_user','original_selection'])

    def test_direct_file_replay_keeps_pinned_version(self):
        details = self.call('catalog_get', type='blueprint', id=self.key)
        self.assertTrue(details['original_delivery']['available'])
        self.publish(b'updated version without playable video')
        self.assertTrue(self.call('catalog_get',type='blueprint',id=self.key)['original_delivery']['available'])
        first = self.call('deliver_original',blueprint_id=self.key)
        again = self.call('deliver_original',blueprint_id=self.key)
        self.assertEqual(first, again)
        self.assertTrue(self.tools.should_yield())
        self.assertEqual(turns.finish(self.conversation_row,self.turn),'completed')
        self.verify(first, ['catalog_get']*2 + ['deliver_original']*2)

    def verify(self, first, path):

        def route():
            self.assertEqual([i['name'] for i in self.trace.calls], path)
            return dict(result_count=len(path), expected_count=len(path))

        def unique():
            with db.tx() as cur:
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='assistant.message' LIMIT 2", (self.cid,))
                events = cur.fetchall()
                self.assertEqual(len(events),1)
                self.assertEqual(db.decode(events[0]['payload'])['assets'][0]['id'],first['asset_id'])
            return dict(resource_count=1,submit_count=0)

        def identity():
            with db.tx() as cur:
                cur.execute('SELECT id,object_ref FROM assets WHERE conversation_id=%s LIMIT 2',(self.cid,))
                rows = cur.fetchall()
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]['id'], first['asset_id'])
            path = self.folder/'result.mov'
            self.tools.store.get(db.decode(rows[0]['object_ref']),path)
            self.assertEqual(path.read_bytes(),self.video)
            return dict(matched_count=1, actual_bytes=len(self.video))

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)
        self.trace.assertion('original_identity_preserved',identity)


if __name__=='__main__':
    unittest.main(verbosity=2)
