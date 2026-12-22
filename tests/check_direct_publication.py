"""Isolated MySQL and real V6 projection. Fixture HTTP and local immutable storage."""
import hashlib
import unittest
from unittest.mock import patch

import check_direct_director as d
from shared import db, direct_workspace, generation_scope, run_state, script_confirmation
from shared.objects import WORKSPACE
import direct_publication


class Publication(unittest.TestCase):
    for name in ('setUp','close_database','arrange','publish','tools','approve','enqueue',
                 'claim','resources','step','inspect','finish'):
        locals()[name] = getattr(d.Director, name)

    def start(self, role='image', *, two=False):
        self.arrange(role)
        if two:
            designs = self.data['design_image_stage']
            designs.append(dict(designs[0], design_id='extra', prompt='extra'))
            self.selection['shot_ids'].append('extra')
            self.publish()
        self.original = self.files()
        self.approve()
        if two:
            self.jid = self.tools().call('run_generation', self.generate)['job_id']
        else:
            self.enqueue(10_000 if role=='image' else 40_000)
        if role=='image':
            self.transport = d.fake(dict(data=[dict(url=d.URL, size='2048x2048', output_format='jpeg')]))
            self.raw = d.generated('mjpeg','2048x2048')
            d.response(self.download,self.raw)
        else:
            self.transport = d.fake(dict(id='original'))
            self.step()
            self.transport.send.assert_awaited_once()
            self.transport = d.fake(dict(id='original',status='succeeded',content=dict(video_url=d.URL)))
            self.raw = d.generated('mp4','864x496',frames=97)
            d.response(self.download,self.raw,'video/mp4')

    def files(self):
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(self.cid,))
            manifest = db.decode(cur.fetchone()['workspace'])
            cur.execute('SELECT path,object_ref FROM conversation_workspace_files WHERE conversation_id=%s '
                        'AND is_deleted=0 LIMIT 10',(self.cid,))
            self.assertEqual({r['path']:db.decode(r['object_ref']) for r in cur.fetchall()},manifest)
        return manifest

    def check_result(self, expected, *, inline=True):
        self.assertEqual(self.finish(),expected)
        self.transport.send.assert_awaited_once()
        self.cli.assert_not_called()
        with db.tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertEqual(result['plan_update'],'attached' if inline else 'unavailable')
            self.assertNotIn('object_ref',str(result))
            self.assertEqual(result['phase'], self.phase)
            rows = result['design_results' if self.phase == 'design' else 'video_results']
            self.assertEqual([r['asset_id'] for r in rows if r['status'] == 'completed'],
                             [direct_publication.direct_takes.asset_id(self.jid, t) for t in result['delivered']])
            self.assertFalse(any('asset_id' in r for r in rows if r['status'] != 'completed'))
            cur.execute("SELECT units FROM credit_transactions WHERE owner_id=%s AND kind='settle' LIMIT 3",
                        (self.uid,))
            self.assertEqual([r['units'] for r in cur.fetchall()],[100_000-expected[2]])
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND ref_id=%s "
                        "AND kind IN ('job.completed','job.failed') LIMIT 2",(self.cid,self.jid))
            self.assertEqual(len(cur.fetchall()),1)
            if inline:
                generation = generation_scope.read(cur,self.cid,'run')
            self.assertTrue(script_confirmation.read(cur,self.cid,'run')['script_confirmed'])
        if not inline:
            self.assertIn('请勿重复生成',result['message'])
            return
        manifest = self.files()
        key = 'runs/run/run_state.json'
        self.assertNotEqual(manifest[key],self.original[key])
        path = self.root/'committed.json'
        self.store.get(manifest[key],path)
        state = run_state.read(path)
        self.assertEqual(generation['targets'],generation_scope.prepare(state,manifest)['targets'])
        row = state['design_image_stage' if self.phase=='design' else 'video_shots'][0]
        self.assertEqual(row['status'],'completed')
        take, = row['takes']
        relative = take['local_path'].removeprefix(WORKSPACE+'/')
        self.assertEqual(manifest[relative]['sha256'],hashlib.sha256(self.raw).hexdigest())
        if self.phase=='design':
            with db.tx() as cur:
                cur.execute("SELECT source_job_id,object_ref,state FROM design_review_states "
                            "WHERE conversation_id=%s AND is_deleted=0 LIMIT 2",(self.cid,))
                review, = cur.fetchall()
                self.assertEqual(review['source_job_id'],self.jid)
                self.assertEqual(review['state'],'pending')
                self.assertEqual(db.decode(review['object_ref']),manifest[relative])
        return state

    def test_video_ready_for_next_stage(self):
        self.start('video')
        self.check_result(('completed',1,60_000,0))

    def test_mixed_batch_only_settled_attached(self):
        self.start(two=True)
        self.step()
        self.transport.send.assert_awaited_once()
        self.transport = d.fake(dict(error=dict(code='InvalidParameter')),400)
        state = self.check_result(('failed',1,90_000,0))
        self.assertFalse(state['design_image_stage'][1].get('takes'))

    def test_recover_after_object_written_and_lease_lost(self):
        self.start()
        write = direct_workspace.write_state
        stored = []
        async def lose(*args, **kw):
            stored.append(await write(*args, **kw))
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s',(self.jid,))
                cur.execute('UPDATE media_job_queue SET lease_until=NOW(6) WHERE job_id=%s',(self.jid,))
            return stored[0]
        self.step()
        with patch.object(direct_workspace,'write_state',lose):
            self.step()
        self.assertEqual(self.inspect(),('running',1,90_000,0))
        self.assertEqual(self.files(),self.original)
        self.check_result(('completed',1,90_000,0))
        self.assertEqual([self.files()['runs/run/run_state.json']],stored)

    def test_rollback_after_generation_sync(self):
        self.start()
        sync = generation_scope.sync
        def rollback(*args, **kw):
            sync(*args, **kw)
            raise RuntimeError('simulated rollback')
        self.step()
        with patch.object(generation_scope,'sync',rollback):
            self.step()
        self.assertEqual(self.inspect(),('running',1,90_000,0))
        self.assertEqual(self.files(),self.original)
        self.check_result(('completed',1,90_000,0))

    def test_parallel_unrelated_change_preserved_after_retry(self):
        self.start()
        self.step()
        name = 'runs/_research/other.json'
        ref = self.original['runs/run/run_state.json']
        async def concurrent(*args, **kw):
            uploaded = await write(*args, **kw)
            if not getattr(self,'concurrent',False):
                self.concurrent = True
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',
                                (db.encode({**self.original,name:ref}),self.cid))
                    d.workspace_projection.apply_changes(cur,self.cid,{name:ref})
            return uploaded
        write = direct_workspace.write_state
        with patch.object(direct_workspace,'write_state',concurrent):
            self.check_result(('completed',1,90_000,0))
        self.assertEqual(self.files()[name],ref)

    def test_edited_while_publishing_does_not_overwrite(self):
        self.start()
        self.step()
        write = direct_workspace.write_state
        async def edit(*args, **kw):
            ref = await write(*args, **kw)
            self.data['design_image_stage'][0]['prompt'] = 'new version'
            self.publish()
            self.latest = self.files()
            return ref
        with patch.object(direct_workspace,'write_state',edit):
            self.check_result(('completed',1,90_000,0),inline=False)
        self.assertEqual(self.files(),self.latest)

    def test_projection_removed_during_upload(self):
        self.start()
        self.step()
        write = direct_workspace.write_state

        async def remove(*args, **kw):
            ref = await write(*args, **kw)
            with db.tx() as cur:
                cur.execute("UPDATE generation_plans SET is_deleted=1 WHERE conversation_id=%s AND run_id='run'",
                            (self.cid,))
                self.assertEqual(cur.rowcount, 1)
            return ref
        with patch.object(direct_workspace,'write_state',remove):
            self.check_result(('completed',1,90_000,0),inline=False)
        self.assertEqual(self.files(),self.original)

    def test_retry_ceiling_preserves_assets_and_does_not_resubmit(self):
        self.start()
        self.step()
        with patch.object(direct_workspace,'write_state',side_effect=TimeoutError()) as write:
            self.check_result(('completed',1,90_000,0),inline=False)
        self.assertEqual(write.await_count,direct_publication.value('MEDIA_COLLECTION_RETRIES')+1)
        self.assertEqual(self.files(),self.original)


if __name__ == '__main__':
    unittest.main()
