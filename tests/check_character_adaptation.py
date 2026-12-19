"""Real plan/shot compiler with owned source records, no upstream calls."""
import json
import os
from check_provider_deletion import ProviderDeletion
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator as plans, storyboard_director as director, web_research as research
from scripts.real_machine_hooks import DirectToolEvidence


class CharacterAdaptation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='adaptation-')))
        cache = self.root/'_research/cache'
        cache.mkdir(parents=True)
        self.enterContext(patch.object(plans,'RUNS_ROOT',self.root))
        self.enterContext(patch.multiple(research,RESEARCH_DIR=cache.parent,RESEARCH_CACHE_DIR=cache,
                                          RESEARCH_IMAGES_INDEX=cache/'images_index.json'))
        research._save_research_record('source',{'research_ref_id':'source','recommended_style_id':'style_cinematic_film',
            'shots':[{'title':'出发','duration_sec':6}]},'.analysis.json')
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':self.root.name}))
        self.ids = []
        self.changes = []
        self.operations = []

    def plan(self, **kwargs):
        args = dict(blueprint_id='free_create',topic='出发',script_shots=[{'prompt':'两人在门前停下'}])
        self.operations.append('plan.init')
        state = self.trace.call('plan.init',lambda:plans.init_run_plan(**{**args,**kwargs}),
            lambda s:dict(result_category='compiled',result_count=len(s['video_shots'])))
        self.ids.append(state['run_id'])
        return state

    def amend(self,state,stage,**payload):
        self.operations.append('plan.patch')
        result = self.trace.call('plan.patch',lambda:plans.patch_run_stage(state['run_id'],stage,payload),
            lambda s:dict(result_category='updated',result_revision=s['plan_version']))
        self.assertEqual(result['run_id'],state['run_id'])
        self.assertEqual(result['plan_version'],state['plan_version']+1)
        self.changes.append(result['run_id'])
        return result

    def verify(self,plans_expected,patches=0):
        def route():
            self.assertEqual([item['name'] for item in self.trace.calls],self.operations)
            self.assertEqual(self.operations.count('plan.init'),plans_expected)
            self.assertEqual(self.operations.count('plan.patch'),patches)
            return dict(matched_count=len(self.operations),expected_count=plans_expected+patches)

        def effects():
            self.assertEqual(len(set(self.ids)),plans_expected)
            self.assertEqual(len(list(self.root.glob('*/run_state.json'))),plans_expected)
            return dict(result_count=len(self.ids),expected_count=plans_expected)

        def identity():
            for rid in self.ids:
                state = plans.load_run_state(rid)
                self.assertEqual(state['run_id'],rid)
                self.assertEqual(state['plan_version'],1+self.changes.count(rid))
            return dict(matched_count=len(self.ids),expected_count=plans_expected)

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',effects)
        self.trace.assertion('original_identity_preserved',identity)

    def cast(self, count=1, *, verified=False, source='web_image', width=640):
        import subprocess
        entries, slots = {}, {}
        for index in range(count):
            key = 'image_'+str(index)
            path = research.RESEARCH_CACHE_DIR/(key+'.png')
            subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-y','-f','lavfi',
                            '-i',f'color=white:s={width}x700,format=rgb24','-frames:v','1',
                            '-threads','1',str(path)],check=True,timeout=10)
            entries[key] = dict(image_id=key,ref_token='research_img:'+key,local_path=str(path),
                                visual_domain='二维动漫',source_kind=source)
            slots['role_'+str(index)] = dict(research_img='research_img:'+key,name='角色'+str(index),
                                             direct_use_verified=verified)
        research.RESEARCH_IMAGES_INDEX.write_text(json.dumps(entries))
        return slots

    def test_target_style_preserves_negation_mixed_and_custom_briefs(self):
        for hint,domain in [('二次元，禁止写实电影胶片','二维动漫'),('从写实真人改为三维卡通','三维卡通'),
                            ('破次元，保留原画风',None),('蓝晒剪纸工艺质感',None)]:
            artifact,_ = director._normalize_and_validate_artifact({'script_shots':[{'raw_prompt':'角色挥手',
                'duration_sec':6}]},{'target_style':hint})
            state = self.plan(research_ref_id='source',slot_args={'a':{'adhoc':True,'name':'阿星',
                'visual_domain':'二维动漫'}},**artifact)
            self.assertEqual(state['world_anchor']['target_visual_domain'],domain)
            self.assertNotEqual(state['world_anchor']['base_visual_style'],'写实电影胶片')
        self.verify(4)

    def test_storyboard_cast_aliases_preserve_declared_order_empty_shot_and_original_pack(self):
        slots = self.cast(2,verified=True)
        rows = [dict(shot_id='door',prompt='推开门',present_slots=[' 角色1 ']),
                dict(shot_id='room',prompt='进屋',present_slots=['ROLE_0','Lead_A']),
                dict(shot_id='empty',prompt='门口',present_slots=[])]
        state = self.plan(slot_args=slots,script_shots=rows)
        self.assertEqual([s['present_pack_ids'] for s in state['video_shots']],
                         [['research_image_1'],['research_image_0'],[]])
        self.assertEqual(rows[0]['present_slots'],[' 角色1 '])
        state = self.amend(state,'script',items=[dict(shot_id='door',present_slots=['slot_lead_a'])])
        self.assertEqual(state['video_shots'][0]['present_pack_ids'],['research_image_0'])
        self.assertEqual(state['script_output'][0]['present_slots'],['role_0'])
        hidden = self.plan(slot_args=slots,script_shots=[dict(shot_id='sky',prompt='蓝天',present_slots=[])])
        restored = self.amend(hidden,'script',items=[dict(shot_id='sky',present_slots=['slot_b'])])
        shot = restored['video_shots'][0]
        self.assertEqual(shot['present_pack_ids'],['research_image_1'])
        self.assertEqual([r.get('pack_id') for r in shot['ref_images']],['research_image_1'])
        self.verify(2,2)

    def test_confirmed_image_handoff_checks_actual_shot_binding(self):
        from core import script_handoff
        slots = self.cast(1,verified=True)
        role = 'role_0'
        script = dict(script_doc=dict(video_specs=dict(duration_sec=5,aspect_ratio='9:16')),
            characters_bible=[dict(slot_id=role,name='角色0')],
            scenes=[dict(scene_id='s1',present_slots=[role],action_beat='角色0推开门。',dialogue_lines=[])])
        asset = dict(slot_id=role,ref_token='research_img:image_0',direct_use_verified=True)
        snapshot = dict(script_task_id='t',script_version=1,content_sha256='h',conversation_id='c',
                        production=dict(cast_assets=[asset]),artifact=script)
        board = script_handoff.bind_script_references(dict(script_shots=[dict(shot_id='door',duration_sec=5,
            source_scene_ids=['s1'],dialogue_refs=[],present_slots=['角色0'],raw_prompt='中景，{{action:s1}}')]),script)
        board['script_lineage'] = script_handoff.lineage(snapshot)
        plan = self.plan(slot_args=script_handoff.plan_slots(snapshot,slots),aspect_ratio='9:16',
                         script_shots=board['script_shots'])
        state = plans.load_run_state(plan['run_id'])
        state['conversation_id'] = 'c'
        shot = state['video_shots'][0]
        self.assertEqual([r['pack_id'] for r in shot['ref_images']],['research_image_0'])
        self.assertTrue(script_handoff.verify_compiled(state,board,snapshot))
        shot['shot_spec']['slot_bindings'][role][0]['pack_id'] = 'other'
        with self.assertRaisesRegex(ValueError,'实际出镜素材'):
            script_handoff.verify_compiled(state,board,snapshot)
        self.verify(1)

    def test_reference_preset_requires_unconstrained_compatible_cast(self):
        cast = {'a':dict(adhoc=True,name='小风',visual_domain='二维动漫'),
                'b':dict(adhoc=True,name='小雨',visual_domain='三维卡通')}
        for slots,domain in [({},'写实真人'),(cast,None),({'a':cast['a']},'二维动漫')]:
            state = self.plan(research_ref_id='source',slot_args=slots,script_shots=[])
            self.assertEqual(state['world_anchor']['target_visual_domain'],domain)
        self.verify(3)

    def test_external_mixed_cast_still_needs_per_shot_design(self):
        state = self.plan(style_id='style_cinematic_film',slot_args=self.cast(2,verified=True))
        self.assertEqual(len(state['summary']['cross_style_unadapted_characters']),2)
        state = self.amend(state,'world_adapt',keep_original_character_style=True,allow_raw_research_characters='false')
        self.assertFalse(state['summary']['cross_style_unadapted_characters'])
        self.assertEqual(len(state['summary']['research_character_redraw_targets']),2)
        for target in state['summary']['research_character_redraw_targets']:
            state = self.amend(state,'add_ref_image',title=target['canonical_name']+'定妆图',prompt='正面全身立绘',
                replaces_pack_id=target['pack_id'],source_refs=[target['source_ref_token']],bind_to_shots=target['shot_ids'])
        self.assertFalse(state['summary']['research_character_redraw_targets'])
        self.verify(1,3)

    def test_single_verified_character_does_not_exempt_covers_or_small_images(self):
        for verified,source,width,expected in [('true','web_image',320,0),('false','web_image',640,1),
                (True,'bilibili_cover',640,1),(True,'web_image',319,1)]:
            state = self.plan(slot_args=self.cast(verified=verified,source=source,width=width))
            redraw = state['summary']['research_character_redraw_targets']
            self.assertEqual(len(redraw),expected)
            if redraw:
                self.assertEqual(redraw[0]['width'],width)
        self.verify(4)

    def test_quote_and_execution_recompute_only_selected_shots(self):
        state = self.plan(slot_args=self.cast(),script_shots=[{'prompt':'挥手'},{'prompt':'转身'}])
        first,last = state['video_shots']
        state = self.amend(state,'add_ref_image',title='定妆图',prompt='全身立绘',replaces_pack_id='research_image_0',
            source_refs=['research_img:image_0'],bind_to_shots=[first['shot_id']])
        self.assertEqual(state['summary']['research_character_redraw_targets'][0]['shot_ids'],[last['shot_id']])
        first,last = state['video_shots']
        state['summary'] = {}
        executor._require_adapted_characters(state,[first])
        for phase in ('smoke','batch','repair'):
            for dry in (True,False):
                with self.assertRaisesRegex(PermissionError,'RESEARCH_CHARACTER_REDRAW_REQUIRED'):
                    executor._validate_generation_auth_and_isolation(state['run_id'],state,phase,[],[last],[],dry)
        # A stale bind_to_shots entry must never authorize a reintroduced original.
        first['ref_images'].extend(last['ref_images'])
        state['design_image_stage'][0]['enabled'] = False
        with self.assertRaisesRegex(PermissionError,'RESEARCH_CHARACTER_REDRAW_REQUIRED'):
            executor._require_adapted_characters(state,[first])
        self.verify(1,1)

    def test_new_shots_keep_scene_and_only_visible_global_designs(self):
        state = self.plan(slot_args=self.cast())
        first = state['video_shots'][0]['shot_id']
        state = self.amend(state,'add_ref_image',design_id='look',title='定妆图',prompt='全身立绘',
            replaces_pack_id='research_image_0',source_refs=['research_img:image_0'],bind_to_shots=[first])
        state = self.amend(state,'add_ref_image',design_id='place',title='场景',prompt='古城街道',
                           layer_role='scene',bind_to_shots='all')
        state = self.amend(state,'add_shots',shots=[{'shot_id':'next','prompt':'人物转身'},
            {'shot_id':'sky','characters':[],'prompt':'空镜'}])
        def check_refs(expected):
            for shot, wanted in zip(state['video_shots'],expected,strict=True):
                stages = [r['stage_ref'][7:] for r in shot['ref_images'] if r.get('stage_ref')]
                self.assertCountEqual(stages,wanted)
                self.assertCountEqual(shot['depends_on_design_ids'],wanted)
        check_refs([['look','place'],['place'],['place']])
        self.assertEqual(state['video_shots'][2]['generation_mode'],'定妆图生视频')
        state = self.amend(state,'update_ref_image',design_id='look',bind_to_shots='all')
        state = self.amend(state,'add_shots',shots=[{'shot_id':'back','prompt':'人物入镜'},
            {'shot_id':'empty','present_pack_ids':[],'prompt':'空镜'}])
        check_refs([['look','place'],['look','place'],['place'],['look','place'],['place']])
        from shared import generation_scope
        approval = generation_scope.freeze(generation_scope.prepare(state, {}),'video','batch',['back'])
        self.assertFalse(state['video_shots'][-1].get('superseded_ref_images'))
        state = self.amend(state,'update_ref_image',design_id='look',bind_to_shots=[first])
        state = self.amend(state,'add_shots',shots=[{'shot_id':'last','prompt':'挥手'}])
        check_refs([['look','place']]+[['place']]*5)
        self.assertFalse(generation_scope.matches(generation_scope.prepare(state, {}),approval))
        for index in (1,3,5):
            self.assertIn('research_image_0',[r.get('pack_id') for r in state['video_shots'][index]['ref_images']])
        self.assertEqual(state['design_image_stage'][0]['bind_to_shots'],[first])
        self.assertEqual(state['design_image_stage'][1]['bind_to_shots'],
                         [s['shot_id'] for s in state['video_shots']])
        self.verify(1,7)

    def test_script_visibility_detaches_and_restores_locked_character_design(self):
        state = self.plan(slot_args=self.cast())
        first = state['video_shots'][0]
        key = next(iter(first['shot_spec']['slot_bindings']))
        state = self.amend(state,'add_ref_image',design_id='look',title='定妆图',prompt='全身立绘',
            replaces_pack_id='research_image_0',source_refs=['research_img:image_0'],bind_to_shots='all')
        for visible in (False,True,False):
            state = self.amend(state,'script',items=[{'shot_id':first['shot_id'],'present_slots':[key] if visible else [],
                                                     'visual_action':'空镜' if not visible else '挥手'}])
            shot = state['video_shots'][0]
            self.assertEqual(shot['present_pack_ids'],['research_image_0'] if visible else [])
            self.assertEqual(shot['generation_mode'], '定妆图生视频' if visible else '文生视频')
            self.assertEqual([r.get('stage_ref') for r in shot['ref_images']],['design:look'] if visible else [])
            self.assertEqual(state['design_image_stage'][0]['bind_to_shots'],[first['shot_id']] if visible else [])
        state = self.amend(state,'update_ref_image',design_id='look',bind_to_shots='all')
        self.assertEqual(state['video_shots'][0]['ref_images'],[])
        state = self.amend(state,'update_ref_image',design_id='look',bind_to_shots=[])
        state = self.amend(state,'script',items=[{'shot_id':first['shot_id'],'present_slots':[key]}])
        self.assertEqual([r.get('pack_id') for r in state['video_shots'][0]['ref_images']],['research_image_0'])
        self.verify(1,7)

    def test_explicit_direct_choice_keeps_independent_style_requirement(self):
        state = self.plan(slot_args=self.cast(),style_id='style_cinematic_film')
        state = self.amend(state,'world_adapt',allow_raw_research_characters=True,keep_original_character_style='false')
        with self.assertRaisesRegex(PermissionError,'CROSS_STYLE_UNADAPTED'):
            executor._require_adapted_characters(state,state['video_shots'])
        state = self.amend(state,'world_adapt',keep_original_character_style=True)
        self.assertTrue(state['world_adaptation']['allow_raw_research_characters'])
        executor._require_adapted_characters(state,state['video_shots'])
        self.verify(1,2)

    def test_catalog_rename_preserves_dry_voice_through_script_and_view(self):
        import shutil
        import wave
        from core import loader, media_ops
        self.cast()
        pack = self.root/'characters/char_test'
        pack.mkdir(parents=True)
        shutil.copyfile(research.RESEARCH_CACHE_DIR/'image_0.png',pack/'art.png')
        with wave.open(str(pack/'voice.wav'),'wb') as f:
            f.setparams((1,2,8000,8000,'NONE','not compressed'))
            f.writeframes(bytes(16000))
        (pack/'manifest.json').write_text(json.dumps({
            'schema_version':'template.character/v2','pack_id':'char_test','canonical_name':'小风',
            'entry_type':'单角色','visual_domain':'二维动漫',
            'visual_anchors':{'appearance_features':'蓝衣','absolute_proportions':'正常比例'},
            'views':[dict(role_tag='正面',path='art.png'),dict(role_tag='侧面',path='art.png')],
            'preloaded_audio':[dict(audio_id='voice',path='voice.wav',text='出发')]}))
        self.enterContext(patch.object(loader,'_character_roots',return_value=[pack.parent]))
        loader._character_directory_index.cache_clear()
        self.addCleanup(loader._character_directory_index.cache_clear)
        state = self.plan(slot_args={'lead':'char_test'},enable_audio=True,
                          script_shots=[dict(prompt='开门',speakers=['小风'],dialogue='小风：出发！',voice_direction='小风：轻声')])
        state = self.amend(state,'world_adapt',character_names={'char_test':'新小风'},
                           stylize_characters=False,keep_original_scene=True)
        shot = state['video_shots'][0]
        self.assertEqual(shot['dialogue_text'],'新小风：出发！')
        self.assertEqual(shot['voice_direction'],'新小风：轻声')
        self.assertEqual([s['text'] for s in state['subtitles']],['出发！'])
        self.assertEqual(shot['ref_audios'][0]['canonical_name'],'新小风')
        state = self.amend(state,'script',items=[dict(shot_id=shot['shot_id'],speakers=['新小风'],
                                                       new_dialogue='出发了！')])
        state = self.amend(state,'character_view',pack_id='char_test',view='侧面')
        media_ops.preprocess_run_media(state['run_id'],shot_ids=[shot['shot_id']],upload=False,dry_run=False)
        current = plans.load_run_state(state['run_id'])
        self.assertEqual(current['bound_characters'][0]['canonical_name'],'新小风')
        active = current['video_shots'][0]
        self.assertEqual(active['speakers'],['新小风'])
        self.assertEqual([r['owner_name'] for r in active['ref_images'] if r.get('pack_id')=='char_test'],['新小风'])
        self.assertEqual([(a['pack_id'],a['canonical_name']) for a in active['ref_audios']],
                         [('char_test','新小风')])
        self.verify(1,3)

    def test_direct_character_reference_and_scene_are_distinct(self):
        state = self.plan(style_id='style_cinematic_film')
        shot = state['video_shots'][0]
        ref = dict(ref_token='research_img:painting',task_type='scene_env',visual_domain='二维动漫')
        shot['ref_images']=[ref]
        executor._require_adapted_characters(state,[shot])
        ref['task_type']='character_art'
        with self.assertRaisesRegex(PermissionError,'CROSS_STYLE_UNADAPTED'):
            executor._require_adapted_characters(state,[shot])
        self.verify(1)

    close_database = ProviderDeletion.close_database

    def test_preupgrade_batch_only_queries_accepted_original_and_blocks_new_shot(self):
        from shared import db, generation_settings, provider
        from generation_fixtures import authorize
        ProviderDeletion.setUp(self)
        job,_ = ProviderDeletion.fixture(self,state=None,running=True)
        with db.tx() as cur:
            cur.execute('SELECT id,owner_id FROM conversations WHERE id=%s',(job['conversation_id'],))
            settings = generation_settings.resolve(cur,cur.fetchone())
        state = self.plan(slot_args=self.cast(),generation_settings=settings,script_shots=[{'prompt':'挥手'},{'prompt':'转身'}])
        rid = state['run_id']
        names = [shot['shot_id'] for shot in state['video_shots']]
        key = provider.request_key(job['id'],'video',names[0],'primary')
        with db.tx() as cur:
            authorize(cur,job['id'],names,state=state)
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id) "
                "VALUES(%s,%s,'video',%s,%s,'accepted','owned-video')",(job['id'],key,names[0],job['conversation_id']))
        plans.authorize_run_generation(rid,'batch',names)
        calls = []

        def upstream(cmd):
            calls.append(cmd[-3:])
            self.assertEqual(cmd[-3:],['task','get','owned-video'])
            return {'ok':True,'data':{'task_id':'owned-video','status':'running'}}

        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}), \
                patch.object(executor,'default_updream_runner',upstream):
            self.operations.append('generation.batch')
            result = self.trace.call('generation.batch',
                lambda:executor.run_generation(rid,phase='batch',shot_ids=names,runner=upstream),
                lambda r:dict(result_category='collection',result_count=len(r['video_results'])))
        self.assertTrue(result['halted'])
        self.assertEqual(calls,[['task','get','owned-video']])
        with db.tx() as cur:
            cur.execute("SELECT item_id,request_key,task_id FROM provider_attempts WHERE job_id=%s LIMIT 3",(job['id'],))
            rows = cur.fetchall()

        def route():
            self.assertEqual([c['name'] for c in self.trace.calls],['plan.init','generation.batch'])
            return dict(matched_count=len(calls),expected_count=1)

        def effects():
            self.assertEqual(len(rows),1)
            self.assertEqual({row['shot_id'] for row in result['video_results']},set(names))
            return dict(result_count=len(rows),expected_count=1)

        def scope():
            self.assertEqual(rows[0],dict(item_id=names[0],request_key=key,task_id='owned-video'))
            return dict(matched_count=len(rows),expected_count=1)

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',effects)
        self.trace.assertion('original_identity_preserved',scope)

    def test_storyboard_and_plan_choose_independent_or_chain_root(self):
        for chained in (False,True):
            rows = [dict(shot_id='shot_01',raw_prompt='开门',duration_sec=6),
                    dict(shot_id='shot_02',raw_prompt='走出门',duration_sec=6,is_hero_smoke_shot=True)]
            if chained:
                rows[1]['continue_from_shot']='shot_01'
            artifact,warnings = director._normalize_and_validate_artifact({'script_shots':rows},{})
            expected = 'shot_01' if chained else 'shot_02'
            self.assertEqual([r['shot_id'] for r in artifact['script_shots'] if r['is_hero_smoke_shot']],[expected])
            self.assertEqual(any('接力链起点' in w for w in warnings),chained)
            state = self.plan(**artifact)
            self.assertEqual(state['summary']['hero_smoke_shot_id'],expected)
            self.assertEqual(self.plan(script_shots=rows)['summary']['hero_smoke_shot_id'],expected)
        self.verify(4)


if __name__ == '__main__':
    unittest.main()
