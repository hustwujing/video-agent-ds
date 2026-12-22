"""Explicit V6 video references. SQL cases opt in on a disposable loopback server."""
import json
import os
import unittest
from unittest.mock import patch

from shared import db, direct_video_refs as refs, generation_scope, run_state
from test_direct_story import state


IMAGE, VIDEO, AUDIO = 'image_reference_asset_id', 'video_reference_asset_id', 'audio_reference_asset_id'
CLEAR = 'clear_video_references'
A, B = 'a' * 32, 'b' * 32


class Selectors(unittest.TestCase):
    def setUp(self):
        self.row = state()['video_shots'][0]
        self.row['direct_video_refs'] = {'shot_id': 's', VIDEO: A}

    def test_refuse_forged_or_cross_target_selector(self):
        for bad in (None, {}, [A], {'shot_id':'s', AUDIO:B}, {'shot_id':'x',VIDEO:A},
                    {'shot_id':'s',IMAGE:A,VIDEO:B,AUDIO:'c'*32}, {'shot_id':'s',VIDEO:A,AUDIO:A},
                    {'shot_id':'s',VIDEO:A,'url':'private'}, {'shot_id':'s',IMAGE:True},
                    {'shot_id':'s',VIDEO:'upl_1234567890'}, {'shot_id':'s',VIDEO:A,AUDIO:None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                refs.attachments(dict(self.row, direct_video_refs=bad))
        for bad in (dict(enable_audio=True), dict(enable_audio=0), dict(shot_spec=None),
                    dict(shot_spec={'audio_enabled': True}), dict(shot_spec={'audio_enabled':False,VIDEO:B}),
                    dict(shot_spec={'audio_enabled':False,'enable_audio':True}), dict(audio_enabled=True),
                    dict(ref_audios=[{'upload_id':'old'}]),dict(ref_images=[{'asset_id':A}]),
                    dict(source_clip_asset_id='upload://x'), dict(continue_from_shot='prev'),
                    dict(requires_source_video=True), dict(ref_videos=['clip']), {VIDEO:A}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                refs.attachments(dict(self.row, **bad))

    def test_no_automatic_adoption(self):
        self.row.pop('direct_video_refs')
        self.row.update(source_clip_asset_id='upload://video',ref_audios=[{'upload_id':'voice'}])
        self.assertEqual(refs.attachments(self.row), ())

    def test_attachments_order_and_hash(self):
        plan = state()
        original = generation_scope.prepare(plan, {})['targets']['video']['s']
        for visual in (IMAGE,VIDEO):
            self.row['direct_video_refs'] = {'shot_id':'s',visual:A}
            self.row['shot_spec']['audio_enabled'] = False
            self.assertEqual(refs.attachments(self.row), (A,))
            self.row['direct_video_refs'][AUDIO] = B
            with self.assertRaises(ValueError):
                refs.attachments(self.row)
            self.row['shot_spec']['audio_enabled'] = True
            self.assertEqual(refs.attachments(self.row), (A,B))
            self.assertNotEqual(original,generation_scope.prepare(dict(plan,video_shots=[self.row]),{})['targets']['video']['s'])


@unittest.skipUnless(os.getenv('DIRECT_VIDEO_REFS_MYSQL') == '1', 'requires temporary local MySQL')
class Binding(unittest.TestCase):
    def setUp(self):
        import check_direct_materials as fixtures
        import mcp
        from core.orchestrator import init_run_plan
        self.assertIn(os.getenv('XIAOBAI_DB_HOST','127.0.0.1'), ('127.0.0.1','localhost','::1'))
        self.call_tool = mcp.call_tool
        self.host = fixtures.Materials()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        host = self.host
        host.data = init_run_plan(blueprint_id='free_create', max_shots=2, _persist=False, resolution='480p',
                run_id='run',aspect_ratio='16:9',conversation_id=host.cid,
                generation_settings=host.data['generation_settings'],
                script_shots=[dict(duration_sec=4, visual_action='圆球滚动', dialogue_mode='none',enable_audio=audio)
                              for audio in (False,True)])
        host.publish()
        self.quiet,self.sound = [s['shot_id'] for s in host.data['video_shots']]
        self.before = self.saved()
        self.video = host.upload('clip.mp4','color=blue:s=320x320:r=5')
        self.tools = host.tools()

    def saved(self):
        host = self.host
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s AND owner_id=%s',(host.cid,host.uid))
            manifest = db.decode(cur.fetchone()['workspace'])
        return run_state.read(host.store.local/host.store.key(manifest['runs/run/run_state.json']))

    def call(self, data, *, failure=False, code="invalid_input",stage="bind_uploads"):
        from shared import telemetry
        args = dict(run_id='run',stage=stage,payload=data)
        with self.assertLogs(telemetry.log,level='INFO') as observed:
            result = self.call_tool(self.tools,dict(name='plan_patch',arguments=args))
        events = [json.loads(r.getMessage()) for r in observed.records if r.getMessage().startswith('{')]
        tools = [e for e in events if e['event'] in ('mcp.start','mcp.end')]
        self.assertEqual([(e['event'],e['operation']) for e in tools],
                         [('mcp.start','plan_patch'),('mcp.end','plan_patch')])
        self.assertEqual(tools[0]['call_id'],tools[1]['call_id'])
        self.assertEqual(tools[1]['outcome'],'failed' if failure else 'completed')
        self.assertNotIn('object_ref',str(result))
        self.assertNotIn(self.video,str(result))
        if failure:
            self.assertEqual(tools[1]['error_code'],code)
            self.assertEqual(tools[1]['side_effect_state'],'none')
            self.assertIn('__mcp_error__',result)
        else:
            self.assertFalse(any(r.levelno >= 40 for r in observed.records))
        return result

    def test_reject_conflicts_before_publication(self):
        for invalid in ({VIDEO:self.video}, {AUDIO:A}, {VIDEO:self.video,IMAGE:A}, {CLEAR:1},
                        {VIDEO:self.video,'asset_ids':[A]}, {VIDEO:self.video,'audio_role':'voice'},
                        {VIDEO:self.video,CLEAR:True}, {VIDEO:self.video,'shot_ids':[]},
                        {VIDEO:self.video,'shot_ids':[self.quiet,self.quiet]},
                        {IMAGE:self.video}, {VIDEO:self.video,'shot_ids':[self.quiet,self.sound]},
                        {VIDEO:A}, {VIDEO:self.video,AUDIO:A}, {VIDEO:self.video,'shot_ids':['miss']}):
            self.tools = self.host.tools()
            data = invalid if len(invalid)==1 and VIDEO in invalid else {'shot_ids':[self.quiet],**invalid}
            self.call(data,failure=True)
        self.assertEqual(self.before,self.saved())
        self.host.not_enqueued()

    def test_ordinary_edit_cannot_replace_selection(self):
        from tools import Tools
        self.call({'shot_ids':[self.quiet],VIDEO:self.video})
        original = self.saved()
        image = self.host.upload('source.png','color=blue:s=320x320:r=1')
        with patch.object(Tools,'cli',side_effect=self.host.compile):
            self.call({'shot_ids':[self.quiet],'asset_ids':[image]},failure=True)
        self.assertEqual(self.host.calls,['upload-add','plan-patch'])
        self.assertEqual(self.saved(),original)
        self.host.not_enqueued()

    def test_wrong_stage_and_cross_conversation(self):
        self.call(dict(items=[dict(shot_id=self.quiet,direct_video_refs={VIDEO:self.video})]),
                  failure=True,stage='script')
        self.call(dict(items=[dict(shot_id=self.quiet,**{VIDEO:self.video})]),failure=True,stage='script')
        other = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES (%s,%s,'test',%s,'{}')",
                        (other,self.host.uid,other))
            cur.execute("UPDATE assets SET conversation_id=%s WHERE conversation_id=%s AND id=%s",
                        (other,self.host.cid,self.video))
            self.assertEqual(cur.rowcount,1)
        self.call({'shot_ids':[self.quiet],VIDEO:self.video},failure=True)
        self.assertEqual(self.before,self.saved())
        self.host.not_enqueued()

    def test_compare_and_swap(self):
        import plan_uploads
        original = plan_uploads.transfer
        def advance(store, action, *args, **kwargs):
            result = original(store,action,*args,**kwargs)
            if action == 'put':
                self.host.data['plan_version'] += 1
                self.host.publish()
            return result
        with patch.object(plan_uploads,'transfer',side_effect=advance):
            self.call({'shot_ids':[self.quiet],VIDEO:self.video},failure=True,code='workspace_changed')
        self.assertEqual(self.before | {'plan_version':self.before['plan_version']+1},self.saved())
        self.host.not_enqueued()

    def test_recheck_asset_after_storage(self):
        import plan_uploads
        original = plan_uploads.assets
        calls = []
        def recheck(cur, cid, ids):
            calls.append(tuple(ids))
            if len(calls)==2:
                cur.execute("UPDATE assets SET is_deleted=1 WHERE conversation_id=%s AND id=%s",(cid,self.video))
            return original(cur,cid,ids)
        with patch.object(plan_uploads,'assets',side_effect=recheck):
            self.call({'shot_ids':[self.quiet],VIDEO:self.video},failure=True)
        self.assertEqual(calls,[(self.video,)]*2)
        self.assertEqual(self.before,self.saved())
        self.host.not_enqueued()

    def check_story(self, row, expected):
        from shared import direct_story
        from test_direct_media_adapters import adapter
        chosen = direct_story._inputs(row,'video')
        self.assertEqual(chosen,expected)
        prompt = direct_story._prompt(row,chosen,self.tools.root)
        intent = direct_story._video(self.saved(),row,prompt)
        self.assertEqual(intent.mode,'image_to_video' if IMAGE in row[refs.FIELD] else 'reference_to_video')
        self.assertIs(intent.enable_audio,len(expected)==2)
        direct_story._check_routes(row,adapter('ark-video').route,intent)

    def test_bind_replay_unbind_and_audio(self):
        image = self.host.upload('source.png','color=blue:s=320x320:r=1')
        audio = self.host.upload('sound.wav','sine=frequency=1000')
        data = {'shot_ids':[self.quiet],VIDEO:self.video}
        with patch.object(self.tools,'restore_metadata',side_effect=AssertionError('broad hydration')):
            first = self.call(data)
            self.assertEqual(first,self.call(data))
        saved = self.saved()
        self.assertEqual(saved['plan_version'],self.before['plan_version']+1)
        with db.tx() as cur:
            projection = generation_scope.read(cur,self.host.cid,'run')
            cur.execute('SELECT COUNT(*) AS n FROM tool_receipts WHERE turn_id=%s AND conversation_id=%s',
                        (self.host.turn['id'],self.host.cid))
            self.assertEqual(cur.fetchone()['n'],1)
        self.assertEqual(projection['plan_version'],saved['plan_version'])
        self.assertEqual(projection['targets']['video'],generation_scope.prepare(saved,{})['targets']['video'])
        quiet,sound = saved['video_shots']
        self.check_story(quiet,(self.video,))
        self.assertEqual(refs.attachments(sound),())
        self.assertEqual(self.before['post_assembly'],saved['post_assembly'])
        self.assertFalse(quiet.get('source_clip_asset_id'))
        self.assertFalse(quiet.get('ref_audios'))
        self.call({'shot_ids':[self.sound],IMAGE:image,AUDIO:audio})
        self.check_story(self.saved()['video_shots'][1],(image,audio))
        self.call({'shot_ids':[self.quiet],IMAGE:image})
        self.check_story(self.saved()['video_shots'][0],(image,))
        with db.tx() as cur:
            cur.execute("UPDATE assets SET media_type='audio/x-wav' WHERE conversation_id=%s AND id=%s",
                        (self.host.cid,audio))
        self.call({'shot_ids':[self.sound],VIDEO:self.video,AUDIO:audio})
        self.check_story(self.saved()['video_shots'][1],(self.video,audio))
        self.call({'shot_ids':[self.quiet],CLEAR:True})
        quiet,sound = self.saved()['video_shots']
        self.assertEqual(refs.attachments(quiet),())
        self.assertEqual(refs.attachments(sound),(self.video,audio))
        self.assertEqual(self.before['video_shots'][0],quiet)
        self.host.not_enqueued()


if __name__ == '__main__':
    unittest.main()
