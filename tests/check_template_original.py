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

    def test_pinned_template_members_require_consent_and_publish_once(self):
        from PIL import Image
        from shared import template_sources
        import template_binding

        pack = 'char_' + self.key
        portrait = self.folder / 'front.png'
        Image.new('RGB', (128, 96), '#2581aa').save(portrait)
        image = portrait.read_bytes()
        face, clip = 'views/front.png', 'clips/wave.mp4'

        def package(kind, entity, manifest, files):
            archive = self.folder / (entity + '.zip')
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('files/manifest.json', json.dumps(manifest))
                for name, data in files.items():
                    z.writestr('files/' + name, data)
            materials.publish_item(dict(kind=kind, slug=entity + '_folder', entity_id=entity, title='潮汐',
                metadata=manifest, readiness='ready', file_count=1 + len(files), size_bytes=archive.stat().st_size,
                file_index=[dict(path=name, size=z.getinfo('files/' + name).file_size) for name in files], tags=[], description='',
                package_ref=self.tools.store.put(archive)), self.uid)

        package('character', pack, dict(schema_version='template.character/v2', pack_id=pack,
                canonical_name='小浪', entry_type='character', views=[dict(path=face)]), {face:image})
        package('blueprint', self.key, dict(schema_version='template.blueprint/v3', blueprint_id=self.key,
                variants={'short':dict(shot_ids=['wave'])}, files={'shots':'shots.json'}),
                {clip:self.video, 'shots.json':json.dumps(dict(shots=[dict(shot_id='wave', clip_path=clip)]))})
        token = self.call('catalog_get', type='character', id=pack)['ref_token']
        self.call('catalog_get', type='blueprint', id=self.key)
        state = dict(blueprint_id=self.key, variant_id='short',
            bound_characters=[dict(pack_id=pack, catalog_ref_token=token, selected_view_path=face)],
            video_shots=[dict(shot_id='wave', ref_images=[dict(pack_id=pack, path=face,
                local_path=f'{objects.REPOSITORY}/templates/characters/{pack}_folder/{face}')],
                source_clip_local=f'{objects.REPOSITORY}/templates/blueprints/{self.key}_folder/{clip}')])
        pending = template_sources.prepare(state, 'wave')
        with db.tx() as cur:
            card = interactions.create(cur, self.cid, self.tid, self.lease,
                dict(gate_type='catalog_assets', media_modality='image', selection_mode='multi', title='选择角色',
                     options=[dict(id='hero', label='小浪', ref_token=token)]), workspace=db.fingerprint({}),
                resolved={'hero':dict(media=[dict(kind='image', url='./front.png')])})
            with self.assertRaisesRegex(ValueError, '确认'):
                template_sources.resolve(cur, self.cid, self.tid, pending)
        self.assertEqual(turns.finish(self.conversation_row, self.turn), 'completed')
        self.publish(b'replacement without the pinned clip')
        with db.tx() as cur:
            result = interactions.respond(cur, self.cid, self.uid, card['id'],
                dict(request_id=db.ident(), revision=card['revision'], action='select', selected_ids=['hero']))
        conversation, turn = turns.claim()
        tid = turn['id']
        self.assertEqual(tid, result['turn_id'])
        self.enterContext(library_paths.pinned_task('turn', tid, self.cid))

        def traced(name, call):
            return self.trace.call(name, call, lambda rows:dict(result_count=len(rows), result_category=name))

        sources = traced('template_prepare', lambda:template_sources.prepare(state, 'wave'))
        self.assertEqual(sources, pending)
        with db.tx() as cur:
            turns.assert_running(cur, self.cid, tid, conversation['lease'])
            with self.assertRaises(ValueError):
                template_sources.resolve(cur, self.cid, self.tid, sources)
            verified = traced('template_resolve', lambda:template_sources.resolve(cur, self.cid, tid, sources))
        for src in verified:
            self.tools.store.put(src.path, expected=dict(sha256=src.sha256, size=src.size))

        def publish():
            with db.tx() as cur:
                turns.assert_running(cur, self.cid, tid, conversation['lease'])
                current = template_sources.resolve(cur, self.cid, tid, verified)
                self.assertEqual(current, verified)
                return template_binding.publish(cur, self.cid, current)

        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with db.tx() as cur:
                turns.assert_running(cur, self.cid, tid, conversation['lease'])
                template_binding.publish(cur, self.cid, template_sources.resolve(cur, self.cid, tid, verified))
                raise RuntimeError('rollback')
        with db.tx() as cur:
            cur.execute('SELECT id FROM assets WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())
        binding = traced('template_publish', publish)
        self.assertEqual(traced('template_publish', publish), binding)
        self.assertEqual(turns.finish(conversation, turn), 'completed')

        def route():
            self.assertEqual([r['name'] for r in self.trace.calls], ['catalog_get']*2 +
                             ['template_prepare', 'template_resolve', 'template_publish', 'template_publish'])
            return dict(matched_count=len(self.trace.calls))

        def unique():
            with db.tx() as cur:
                cur.execute('SELECT id FROM assets WHERE conversation_id=%s LIMIT 3', (self.cid,))
                ids = [r['id'] for r in cur.fetchall()]
                self.assertCountEqual(ids, list(binding.values()))
                self.assertEqual(len(ids), 2)
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            return dict(resource_count=len(ids), submit_count=0)

        def identity():
            self.assertEqual([src.item_version for src in verified], [1, 2])
            for src, original in zip(verified, (image, self.video), strict=True):
                aid = binding[src.kind + '_reference_asset_id']
                with db.tx() as cur:
                    cur.execute('SELECT object_ref FROM assets WHERE id=%s AND conversation_id=%s', (aid, self.cid))
                    ref = db.decode(cur.fetchone()['object_ref'])
                self.assertNotEqual(ref['sha256'], src.package_sha256)
                dest = self.folder / (aid + '.bin')
                self.tools.store.get(ref, dest)
                self.assertEqual(dest.read_bytes(), original)
            return dict(matched_count=len(verified))

        self.trace.assertion('dedicated_tools_first', route)
        self.trace.assertion('no_duplicate_side_effects', unique)
        self.trace.assertion('original_identity_preserved', identity)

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
