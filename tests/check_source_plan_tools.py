"""Actual director tools, compiler processes, owned SQL/object storage; no cloud calls."""
import json
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
import check_post_audio_tools as fixture
from shared import db, generation_scope, library_paths
from shared.errors import OperationError
from tools import BY_NAME, validate
from v6_research_hooks import research_evidence
from shared.workspace import read_state


class SourcePlanTools(lab.RealMySQL):
    def setUp(self):
        fixture.PostAudioTools.setUp(self)
        from core.loader import load_adapter_policy
        (self.folder / 'templates/platform/model_adapter_policy.json').write_text(json.dumps(load_adapter_policy()))
    tool = fixture.PostAudioTools.tool
    workspace = fixture.PostAudioTools.workspace

    @research_evidence({'tools.ask_user': 2})
    def test_parallel_ask_user_publishes_all_questions_once_on_replay(self):
        from shared import interactions
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('parallel-cards')
            item = dict(gate_type='clarify_choice',title='主色',options=[dict(id='a',label='蓝色')])
            args = dict(item, parallel=[dict(item,title='时间',options=[dict(id='b',label='夜晚')])])
            first = tool.call('ask_user', args)
            self.assertEqual(tool.call('ask_user', args), first)
            self.assertEqual([row['title'] for row in first['cards']], ['主色', '时间'])
            with db.tx() as cur:
                self.assertEqual(len(interactions.page(cur, self.cid)['items']), 2)

    @research_evidence({'tools.plan_init': 2})
    def test_plan_init_clears_writer_focus_only_after_successful_publication(self):
        from shared.director_context import select_writer
        task=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,effective_settings) VALUES(%s,%s,'failed','{}')",
                        (task,self.cid))
            select_writer(cur,self.cid,task)
        with library_paths.bound(self.folder/'templates'):
            tool=self.tool('writer-plan-focus')
            with self.assertRaises(ValueError):
                tool.call('plan_init',{'blueprint':'free_create','resolution':''})
            with db.tx() as cur:
                cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(self.cid,))
                self.assertEqual(cur.fetchone()['writer_task_id'],task)
            tool.call('plan_init',{'blueprint':'free_create','resolution':'720p','topic':'原创教室'})
        with db.tx() as cur:
            cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(self.cid,))
            self.assertIsNone(cur.fetchone()['writer_task_id'])

    @research_evidence({'tools.plan_init': 3})
    def test_resolution_choices_compile_with_actual_cli_and_preserve_plan_value(self):
        with library_paths.bound(self.folder / 'templates'):
            for resolution in ('480p', '720p', '1080p'):
                with self.subTest(resolution=resolution):
                    tool = self.tool('resolution-' + resolution)
                    result = tool.call('plan_init', {'blueprint': 'free_create',
                        'topic': '原创教室', 'resolution': resolution})
                    rid = result.get('run_id') or result['view']['run_id']
                    self.assertEqual(read_state(tool.root, rid)['resolution'], resolution)
                    validate('post_assemble', {'run_id': rid, 'resolution': resolution})
            validate('post_assemble', {'run_id': rid})
            validate('plan_init', {'blueprint': 'free_create'})

    @research_evidence({'tools.plan_init': 12, 'tools.post_assemble': 10})
    def test_resolution_rejection_precedes_io_and_allows_only_corrected_parameters(self):
        before = self.workspace()
        for name in ('plan_init', 'post_assemble'):
            for value in ('1920x1080', '1080P', '4k', '', 'private-value'):
                with self.subTest(tool=name, value=value):
                    tool = self.tool(name + '-' + value)
                    args = {'resolution': value, **({'run_id': self.run} if name == 'post_assemble' else {})}
                    with patch.object(tool, 'cli', side_effect=AssertionError('CLI must not start')), \
                         patch.object(db, 'connect', side_effect=AssertionError('SQL must not start')):
                        with self.assertRaises(ValueError) as caught:
                            tool.call(name, args)
                        message = str(caught.exception)
                        for expected in ('resolution', '480p', '720p', '1080p'):
                            self.assertIn(expected, message)
                        if value:
                            self.assertNotIn(value, message)
                        self.assertTrue(tool.suppress_assistant)
                        with self.assertRaises(OperationError) as repeated:
                            tool.call(name, args)
                        self.assertEqual(repeated.exception.failure.code, 'tool_same_input_rejected')
        self.assertEqual(self.workspace(), before)
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('corrected-resolution')
            with self.assertRaisesRegex(ValueError, 'resolution'):
                tool.call('plan_init', {'blueprint': 'free_create', 'resolution': ''})
            result = tool.call('plan_init', {'blueprint': 'free_create', 'resolution': '720p', 'topic': '原创教室'})
            rid = result.get('run_id') or result['view']['run_id']
            self.assertEqual(read_state(tool.root, rid)['resolution'], '720p')

    def init(self, **shot):
        result = self.tool('initial-' + db.ident()).call('plan_init', {
            'blueprint': 'free_create', 'topic': '原创教室',
            'script_shots': [{'prompt': '窗前的老师抬头。', 'dialogue': '早上好。', **shot}]})
        return result.get('run_id') or result['view']['run_id']

    @research_evidence({'tools.plan_init': 1, 'tools.run_get': 3, 'tools.request_approval': 1, 'tools.plan_patch': 1})
    def test_missing_source_is_rejected_before_paid_card_and_visible_in_read_view(self):
        with library_paths.bound(self.folder / 'templates'):
            rid = self.init(requires_source_video=True)
            view = self.tool('view').call('run_get', {'run_id': rid})
            self.assertEqual(view['summary']['missing_reference_video_shot_ids'], ['shot_01'])
            with self.assertRaises(OperationError) as caught:
                self.tool('approval').call('request_approval', {'run_id': rid, 'phase': 'smoke', 'shot_ids': ['shot_01'], 'summary': '仅试拍'})
            failure = caught.exception.failure
            self.assertEqual(failure.code, 'generation_quote_failed')
            self.assertEqual(failure.phase, 'generation_quote')
            self.assertEqual(failure.side_effect_state, 'none')
            self.assertFalse(failure.retryable)
            self.assertEqual(failure.message, '无法报价：缺少必需参考素材（失败 1 项，阻塞 0 项）')
            self.assertEqual(failure.guidance, '核对原依赖与当前方案后重新报价；尚未提交生成')
            with db.tx() as cur:
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            rejected_view = self.tool('view-rejected').call('run_get', {'run_id': rid})
            self.assertEqual(rejected_view['summary']['missing_reference_video_shot_ids'], ['shot_01'])
            self.tool('edit').call('plan_patch', {'run_id': rid, 'stage': 'shot_refs',
                'payload': {'shot_id': 'shot_01', 'requires_source_video': False}})
            self.assertEqual(self.tool('view-edited').call('run_get', {'run_id': rid})['summary']['missing_reference_video_shot_ids'], [])

    @research_evidence({'tools.plan_init': 2, 'tools.plan_patch': 2, 'tools.run_get': 2, 'tools.request_approval': 2})
    def test_native_audio_and_subtitle_edits_invalidate_exact_sql_paid_scope(self):
        with library_paths.bound(self.folder / 'templates'):
            rid = self.init(native_bgm=False, native_subtitles=False)
            with db.tx() as cur:
                original = generation_scope.read(cur, self.cid, rid)
                frozen = generation_scope.freeze(original, 'video', 'smoke', ['shot_01'])
                aid = db.ident()
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) "
                            "VALUES(%s,%s,%s,'smoke',%s,'owned consent',%s,'approved')",
                            (aid, self.cid, rid, aid, db.encode(frozen)))
            self.tool('edit-audio').call('plan_patch', {'run_id': rid, 'stage': 'shot_refs',
                'payload': {'shot_id': 'shot_01', 'native_bgm': True, 'native_subtitles': True}})
            with db.tx() as cur:
                current = generation_scope.read(cur, self.cid, rid)
                self.assertFalse(generation_scope.matches(current, frozen))
                cur.execute('SELECT status,scope FROM approvals WHERE id=%s', (aid,)); row = cur.fetchone()
                self.assertEqual(row['status'], 'invalidated')
                self.assertEqual(db.decode(row['scope']), frozen)
            view = self.tool('view-audio').call('run_get', {'run_id': rid})
            self.assertTrue(view['video_shots'][0]['native_bgm'])
            self.assertTrue(view['video_shots'][0]['native_subtitles'])
            music = self.init(dialogue='', dialogue_mode='none', enable_audio=True, native_bgm=True,
                              voice_direction='无对白，风铃与柔和弦乐。')
            with db.tx() as cur:
                cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s AND run_id=%s',
                            (self.cid, music))
            card = self.tool('music-approval').call('request_approval', {'run_id': music, 'phase': 'smoke',
                'shot_ids': ['shot_01'], 'summary': '仅环境音与弦乐，无对白'})
            self.assertEqual(card['quote']['domain'], 'video')
            music_view = self.tool('music-view').call('run_get', {'run_id': music})
            self.assertTrue(music_view['video_shots'][0]['adapter_routes']['primary']['params']['sound'])
            self.tool('music-spoken').call('plan_patch', {'run_id': music, 'stage': 'shot_refs',
                'payload': {'shot_id': 'shot_01', 'dialogue_mode': 'spoken'}})
            with self.assertRaisesRegex(ValueError, '台词'):
                self.tool('missing-dialogue').call('request_approval', {'run_id': music, 'phase': 'smoke',
                    'shot_ids': ['shot_01'], 'summary': '对白未填写，必须拒绝'})

    @research_evidence({'tools.plan_init': 1})
    def test_declared_options_reject_string_boolean_without_publishing_workspace(self):
        props = BY_NAME['plan_init']['properties']['script_shots']['items']['properties']
        for key in ('native_bgm', 'native_subtitles', 'requires_source_video'):
            self.assertEqual(props[key]['type'], ['boolean', 'null'])
        self.assertEqual(props['present_slots']['type'], 'array')
        self.assertIn('none', props['dialogue_mode']['enum'])
        with library_paths.bound(self.folder / 'templates'):
            before = self.workspace()
            with self.assertRaises((OperationError, ValueError)) as caught:
                self.init(native_bgm='false')
            self.assertIn('native_bgm', str(caught.exception))
            self.assertEqual(before, self.workspace())

    @research_evidence({'tools.plan_init': 1, 'tools.run_get': 1, 'tools.request_approval': 1, 'tools.plan_patch': 2})
    def test_45_second_quote_and_exact_authorization_follow_compiled_duration(self):
        with library_paths.bound(self.folder / 'templates'):
            rid=self.init(duration_sec=45,dialogue='',dialogue_mode='none',enable_audio=False)
            view=self.tool('long-view').call('run_get',{'run_id':rid})
            shot=view['video_shots'][0]
            self.assertEqual(shot['duration_sec'],45)
            self.assertEqual(shot['adapter_routes']['primary']['params']['duration'],45)
            with db.tx() as cur:
                cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s AND run_id=%s',
                            (self.cid,rid))
            card=self.tool('long-approval').call('request_approval',{'run_id':rid,'phase':'smoke',
                'shot_ids':['shot_01'],'summary':'确认45秒连续镜头'})
            item=card['quote']['items'][0]
            self.assertEqual(item['seconds'],45)
            self.assertEqual(item['credits'],round(45*view['budget']['rate_per_video_sec']))
            before=self.workspace()
            with self.assertRaises(OperationError):
                self.tool('too-long').call('plan_patch',{'run_id':rid,'stage':'shot_refs',
                    'payload':{'shot_id':'shot_01','duration_sec':61}})
            self.assertEqual(self.workspace(),before)
            self.tool('long-edit').call('plan_patch',{'run_id':rid,'stage':'shot_refs',
                'payload':{'shot_id':'shot_01','duration_sec':44}})
            with db.tx() as cur:
                cur.execute('SELECT status,scope FROM approvals WHERE id=%s',(card['approval_id'],))
                approval=cur.fetchone()
                self.assertEqual(approval['status'],'invalidated')
                self.assertFalse(generation_scope.matches(generation_scope.read(cur,self.cid,rid),db.decode(approval['scope'])))
                cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())


if __name__ == '__main__':unittest.main(verbosity=2)
