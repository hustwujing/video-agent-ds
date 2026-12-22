"""Real SQL/CLI writer→storyboard→plan contract; both remote models are injected."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
import unittest

import check_real_machine_expansion as lab
from todos_writer_evidence import handoff
import check_writer_confirmation as fixtures
from shared import db, director_model_requests as ledger, library_paths, script_confirmation
from shared.workspace import read_state


class ScriptHandoff(lab.RealMySQL):
    setUp = fixtures.WriterConfirmation.setUp
    tool = fixtures.WriterConfirmation.tool
    workspace = fixtures.WriterConfirmation.workspace
    response = fixtures.WriterConfirmation.response
    model = fixtures.WriterConfirmation.model
    card = fixtures.WriterConfirmation.card
    reply = fixtures.WriterConfirmation.reply

    @handoff('plan_init create ask_user reply director_storyboard_a2a plan_patch revise')
    def test_existing_run_rewrite_roundtrip_keeps_identity_and_requires_new_consent(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('existing-run')
            initial = tool.call('plan_init',{'blueprint':'free_create','topic':'旧作','aspect_ratio':'9:16',
                'script_shots':[{'shot_id':'s1','duration_sec':5,'prompt':'小安在窗前。','dialogue':'早上好。'}]})
            rid = initial.get('run_id') or initial['view']['run_id']
            with db.tx() as cur:
                source = script_confirmation.read(cur,self.cid,rid)
            reply = self.response()
            reply['artifact']['script_doc']['video_specs']={'duration_sec':5,'aspect_ratio':'9:16','enable_audio':True}
            with self.model(reply) as model:
                draft = tool.call('script_writer_a2a',{'action':'create','brief':{
                    'run_id':rid,'plan_version':source['plan_version'],'intent':'把早安改成告别'}})
                self.assertIn('早上好',model.call_args.args[0][-1]['content'])
            self.reply(self.card(tool,draft))
            board = self.storyboard(tool,draft)
            with patch('storyboard.ObjectStore.attachments',return_value=self.store):
                tool.call('plan_patch',{'run_id':rid,'stage':'script','payload':{},
                    'storyboard_task_id':board['task_id'],'storyboard_revision':board['revision']})
            state = read_state(tool.root,rid)
            self.assertEqual(state['run_id'],rid)
            self.assertEqual(state['script_lineage']['script_task_id'],draft['task_id'])
            self.assertIn('明天见',str(state['script_doc']['shots_outline']))
            with db.tx() as cur:
                with self.assertRaisesRegex(ValueError,'版本已变化'):
                    script_confirmation.run_source(cur,{'id':self.cid},rid,source['plan_version'])
                latest = script_confirmation.read(cur,self.cid,rid)
            with self.model(reply):
                revised = tool.call('script_writer_a2a',{'action':'revise','task_id':draft['task_id'],
                    'expected_revision':draft['revision'],'feedback':'保留结尾',
                    'brief':{'run_id':rid,'plan_version':latest['plan_version']}})
            self.assertEqual(revised['artifact_version'],2)

    def draft(self, tool, *, confirm=True):
        reply = self.response()
        reply['artifact']['script_doc']['video_specs'] = {'duration_sec': 5, 'aspect_ratio': '9:16', 'enable_audio': True}
        with self.model(reply):
            draft = tool.call('script_writer_a2a', {'action': 'create', 'brief': {
                'production_mode': 'video', 'topic': '道别', 'duration_sec': 5, 'aspect_ratio': '9:16', 'enable_audio': True}})
        if confirm:self.reply(self.card(tool, draft))
        return draft

    def storyboard(self, tool, draft, *, extra=''):
        body = {'a2a_state': 'completed', 'artifact': {'script_shots': [{
            'shot_id': 's1', 'title': '道别', 'duration_sec': 5,
            'source_scene_ids': ['s1'], 'present_slots': ['A'],
            'raw_prompt': '中景，{{action:s1}} {{l1}}' + extra, 'dialogue_refs': [{'line_id': 'l1'}]}]}}
        def complete(messages, *, request_id, check, observation, **kw):
            check()
            self.sent_requests.append(request_id)
            ledger.finish(request_id, 'completed');observation['side_effect_state']='completed'
            return json.dumps(body, ensure_ascii=False)
        with patch('storyboard.ObjectStore.attachments', return_value=self.store), \
             patch('storyboard.transport.complete', side_effect=complete):
            return tool.call('director_storyboard_a2a', {'action': 'create', 'brief': '按已确认原稿转分镜',
                'script_task_id': draft['task_id'], 'script_version': draft['artifact_version']})

    def plan(self, tool, storyboard):
        with patch('storyboard.ObjectStore.attachments', return_value=self.store):
            return tool.call('plan_init', {'storyboard_task_id': storyboard['task_id'],
                                          'storyboard_revision': storyboard['revision']})

    @handoff('create ask_user reply director_storyboard_a2a plan_init')
    def test_blend_keeps_script_origin_and_dialogue_without_inheriting_segment_consent(self):
        with library_paths.bound(self.folder/'templates'):
            tool = self.tool('handoff-segments')
            draft = self.draft(tool)
            board = self.storyboard(tool,draft)
            ref = {'storyboard_task_id':board['task_id'],'storyboard_revision':board['revision']}
            with patch('storyboard.ObjectStore.attachments',return_value=self.store):
                result = tool.call('plan_init',{**ref,'segments':[{'topic':'开场'},dict(ref,topic='回放')]})
            rid = result.get('run_id') or result['view']['run_id']
            state = read_state(tool.root,rid)
            self.assertEqual([s['shot_id'] for s in state['video_shots']],['seg1_s1','seg2_s1'])
            self.assertEqual([c['shot_id'] for c in state['subtitles']],['seg1_s1','seg2_s1'])
            self.assertEqual(state['subtitles'][1]['start_ms'] - state['subtitles'][0]['start_ms'],5000)
            for segment,shot in zip(state['segments'],state['video_shots'],strict=True):
                self.assertEqual(segment['script_lineage'],dict(conversation_id=self.cid,
                    script_task_id=draft['task_id'],script_version=1,content_sha256=draft['content_sha256']))
                self.assertEqual(shot['source_scene_ids'],['s1'])
                self.assertEqual(shot['dialogue_refs'][0]['line_id'],'l1')
                self.assertIn(state['subtitles'][0]['text'],shot['prompt'])
                from core.confirmed_dialogue import submission_shot
                self.assertEqual(len(submission_shot(shot,state)['confirmed_dialogue']),1)
                with self.assertRaisesRegex(ValueError,'剧本卡片'):
                    submission_shot(dict(shot,dialogue_text='未审台词'),state)
            with db.tx() as cur:
                self.assertFalse(script_confirmation.read(cur,self.cid,rid)['script_confirmed'])
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())

    @handoff('create ask_user reply director_storyboard_a2a plan_init')
    def test_exact_handoff_inherits_only_creative_consent_and_edits_invalidate(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('handoff-exact')
            draft = self.draft(tool)
            storyboard = self.storyboard(tool, draft)
            result = self.plan(tool, storyboard)
            rid = result.get('run_id') or result['view']['run_id']
            self.assertTrue(result['script_confirmation_inherited'])
            from live_writer_workflow import compiled_lineage
            from types import SimpleNamespace
            from time import monotonic
            flow = SimpleNamespace(cid=self.cid, uid=self.uid, directory=self.folder, deadline=monotonic() + 30)
            with patch('shared.objects.ObjectStore', return_value=self.store):
                evidence = compiled_lineage(flow, rid)
                self.assertEqual(evidence['lineage'], {'conversation_id': self.cid, 'script_task_id': draft['task_id'],
                                                       'script_version': 1, 'content_sha256': draft['content_sha256']})
                flow.uid = db.ident()
                with self.assertRaisesRegex(ValueError, 'reference unavailable'):
                    compiled_lineage(flow, rid)
            with db.tx() as cur:
                self.assertTrue(script_confirmation.read(cur, self.cid, rid)['script_confirmed'])
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            state = read_state(tool.root, rid)
            self.assertIn('小安说「明天见。」', state['video_shots'][0]['prompt'])
            # A plan revision must reprove equality, even if its short display is identical.
            prepared = script_confirmation.prepare({**state, 'plan_version': state['plan_version'] + 1})
            with db.tx() as cur:
                db.fence(cur, self.cid, self.lease)
                script_confirmation.sync(cur, self.cid, prepared)
                self.assertFalse(script_confirmation.read(cur, self.cid, rid)['script_confirmed'])

    @handoff('create ask_user reply director_storyboard_a2a plan_init plan_patch plan_patch')
    def test_revised_script_checks_actual_submission_and_silent_shot(self):
        self.enterContext(patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'), *sys.path]))
        from core import executor
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('handoff-revised')
            result = self.plan(tool, self.storyboard(tool, self.draft(tool)))
            rid = result.get('run_id') or result['view']['run_id']
            self.assertTrue(result['script_confirmation_inherited'])
            for i, text in enumerate(('小安：后天见。', '')):
                with db.tx() as cur:
                    original = script_confirmation.read(cur, self.cid, rid)
                tool = self.tool('edit' + str(i))
                tool.call('plan_patch', {'run_id':rid, 'stage':'script_doc',
                    'payload':{'shots_outline':[{'shot_id':'s1', 'dialogue':text}]},
                    'script_version':original['plan_version']})
                state = read_state(tool.root, rid)
                with db.tx() as cur:
                    current = script_confirmation.read(cur, self.cid, rid)
                self.assertFalse(current['script_confirmed'])
                self.assertNotEqual(original['plan_version'], current['plan_version'])
                shot = state['video_shots'][0]
                row = current['script_doc']['shots_outline'][0]
                self.assertEqual(row['dialogue'], text)
                self.assertEqual(row['speakers'], ['小安'] if text else [])
                self.assertEqual([entry['text'] for entry in state['subtitles']], ['后天见。'] if text else [])
                before = deepcopy(shot)
                wire = executor._submission_prompt(shot, [], [], state, has_ref_video=False)
                for body in (row['action'], wire):
                    self.assertNotIn('明天见', body)
                    self.assertEqual(body.count('小安说「后天见。」'), int(bool(text)))
                    if not text:
                        self.assertNotIn('后天见', body)
                with patch.object(executor, 'apply_submission_defaults', return_value=wire+'陌生人说「等我」。'):
                    with self.assertRaisesRegex(ValueError, '未确认'):
                        executor._submission_prompt(shot, [], [], state, has_ref_video=False)
                self.assertNotIn('confirmed_dialogue', shot)
                self.assertEqual(shot, before)

    @handoff('create director_storyboard_a2a plan_init ask_user reply plan_init')
    def test_unconfirmed_or_disabled_cannot_inherit(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('handoff-unconfirmed')
            draft = self.draft(tool, confirm=False)
            board = self.storyboard(tool, draft)
            result = self.plan(tool, board)
            self.assertFalse(result['script_confirmation_inherited'])
            # Prove enabled flag is checked inside the publication transaction.
            self.reply(self.card(tool, draft))
            other = self.tool('handoff-disabled')
            with patch.dict(os.environ, {'XIAOBAI_SCRIPT_CONFIRM_INHERIT_ENABLED':'0'}):
                result = self.plan(other, board)
                self.assertFalse(result['script_confirmation_inherited'])

    @handoff('create ask_user reply director_storyboard_a2a plan_init')
    def test_new_visual_content_requires_review(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('handoff-extra')
            draft = self.draft(tool)
            result = self.plan(tool, self.storyboard(tool, draft, extra='突然出现陌生人。'))
            self.assertFalse(result['script_confirmation_inherited'])

    @handoff('create ask_user reply director_storyboard_a2a edit plan_init', edits=1)
    def test_source_revision_change_between_storyboard_and_plan_is_rejected(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('handoff-stale')
            draft = self.draft(tool)
            board = self.storyboard(tool, draft)
            tool.call('script_writer_a2a', {'action': 'edit', 'task_id': draft['task_id'],
                'expected_revision': draft['revision'], 'dialogue_edits': [{'line_id': 'l1', 'text': '再见。'}]})
            before = self.workspace()
            with self.assertRaisesRegex(ValueError, '已变化'):
                self.plan(tool, board)
            self.assertEqual(self.workspace(), before)


if __name__ == '__main__':unittest.main()
