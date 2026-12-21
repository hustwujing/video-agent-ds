import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


ROOT=Path(__file__).resolve().parents[1]


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,ROOT/path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


class V3DistributedAdaptation(unittest.TestCase):
    def test_director_model_is_fixed_for_every_harness(self):
        runtime=(ROOT/'dsh-worker/runtime.py').read_text()
        frontend=(ROOT/'frontend/studio.js').read_text()
        api=(ROOT/'api/main.py').read_text()
        self.assertIn('model=setting("XIAOBAI_DSH_MODEL")',runtime)
        self.assertNotIn('director-model',api)
        self.assertNotIn('case "pickModel"',frontend)
        self.assertNotIn('切换导演模型',frontend+(ROOT/'frontend/index.html').read_text())

    def test_new_v3_blueprints_replace_the_old_paid_template_case(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        cases={case['id']:case for case in manifest['cases']}
        self.assertNotIn('RM-MATERIAL-SHOOT-001',cases)
        self.assertEqual(cases['RM-V3-GESTURE-001']['selector'],'paid_v3_gesture_control')
        self.assertEqual(cases['RM-V3-SEAWATER-001']['selector'],'paid_v3_seawater_filter')
        tests_root=str(ROOT/'tests')
        if tests_root not in sys.path:sys.path.insert(0,tests_root)
        module=load('v3_paid_cases',Path('tests/run_real_v3_template_shoots.py'))
        self.assertEqual({case['blueprint'] for case in module.SCENARIOS},
                         {'bp_gesture_control_dance','bp_seawater_filter_rewrite'})
        paid={case['selector'] for case in manifest['cases'] if case.get('suite_command')=='tests/run_real_paid_matrix.py'}
        self.assertEqual(paid,{'paid_v3_seawater_single','paid_v3_trouble_batch','paid_duplicate_confirmation',
            'paid_cancel_after_acceptance','paid_restart_after_acceptance','paid_generation_change_mind',
            'paid_edit_restart_mid_execution','paid_edit_change_mind','paid_v3_trouble_sequential'})

    def test_v3_cutover_checks_ddl_before_external_candidate_uploads(self):
        source=(ROOT/'scripts/migrate_shooting_v3.py').read_text()
        source=source[source.index('def main():'):]
        self.assertLess(source.index('manifest = maintenance.snapshot'),source.index('install_distributed_schema()\n        identity'))
        self.assertLess(source.index('install_distributed_schema()\n        identity'),source.index('prepared = prepare'))

    def test_recurring_demo_migration_requires_material_gallery_review(self):
        standard=(ROOT/'docs/standards/01-architecture.md').read_text()
        gallery=(ROOT/'frontend/library.js').read_text()
        for contract in ('小白独有承载面','入库校验','示例包','检索字段与筛选','逐服务同步状态','旧数据直迁'):
            self.assertIn(contract,standard)
        for capability in ('V3 正交分层','场景重构','角色模式','对白方式','声音素材','各服务同步状态'):
            self.assertIn(capability,gallery)

    def test_demo_tools_are_carried_by_xiaobai_control_plane(self):
        tools=(ROOT/'dsh-worker/tools.py').read_text()
        media=(ROOT/'shared/media.py').read_text()
        worker=(ROOT/'edit-worker/main.py').read_text()
        for name in ('reference_discover','reference_analyze','extract_style_frame','run_sandbox_task','cancel_job'):
            self.assertIn('"'+name+'"',tools)
        self.assertIn('reference_candidates',media)
        self.assertIn("kind=='reference_discover'",worker)
        self.assertIn("if kind == 'reference_analyze':", worker)
        self.assertIn('return video_analysis_job.run(job,workspace,store,check)', worker)

    def test_external_model_calls_use_xiaobai_gateways_and_ledgers(self):
        video=(ROOT/'experiments/video-agent/core/video_read.py').read_text()
        research=(ROOT/'experiments/video-agent/core/web_research.py').read_text()
        executor=(ROOT/'experiments/video-agent/core/executor.py').read_text()
        self.assertNotIn('generativelanguage.googleapis.com',video)
        self.assertIn('vision_complete',video)
        self.assertIn('from shared.vision import responses',research)
        self.assertIn('submit_and_wait',executor)

    def test_director_describes_serial_media_audits_truthfully(self):
        runtime=(ROOT/'dsh-worker/runtime.py').read_text()
        director=(ROOT/'dsh-worker/director.md').read_text()
        self.assertIn('同一对话的媒体任务严格串行',runtime)
        self.assertIn('多个 `video_read` 必须对用户表述为“逐镜验收”',runtime)
        self.assertIn('不得承诺或声称并行提交多个验收任务',runtime)
        self.assertIn('同一对话按原媒体任务串行接续，不同时提交多份审片',director)
        self.assertIn('默认不逐镜、逐批或成片调用 `video_read`',director)
        self.assertIn('用户指出具体内容问题或明确要求审片时',director)
        self.assertIn('才对对应原镜头调用 `video_read(mode="qc_audit")`',director)
        self.assertIn('生成与专用合片默认自动 L0 技术检查',runtime)
        self.assertIn('技术通过不代表角色、台词、口型或语义已审片',runtime)
        self.assertIn('`tech_ok=true` 仅代表已完成的技术检查通过',director)
        self.assertIn('不得凭记忆手写、交换 width/height',runtime)

    def test_plan_cli_does_not_eagerly_load_offline_template_migration(self):
        cli=(ROOT/'experiments/video-agent/core/cli.py').read_text()
        prefix=cli[:cli.index('def main()')]
        self.assertNotIn('core.template_importer import',prefix)
        self.assertNotIn('core.template_upgrader import',prefix)
        self.assertIn('elif args.cmd == "template-import":\n            from core.template_importer import',cli)
        self.assertIn('elif args.cmd == "template-upgrade":\n            from core.template_upgrader import',cli)

    def test_script_gate_is_server_side_and_scope_aware(self):
        tools=load('v3_tools',Path('dsh-worker/tools.py')).Tools
        state={'summary':{'has_script_stage':True,'script_filled':False,'hero_smoke_shot_id':'s1'},
               'script_stage':{'status':'pending'},'video_shots':[
                   {'shot_id':'s1','shot_state':'generate','status':'pending','dialogue_text':'','prompt_needs_script_fill':True},
                   {'shot_id':'s2','shot_state':'generate','status':'pending','dialogue_text':'写好了'},
                   {'shot_id':'s3','shot_state':'generate','status':'pending','dialogue_text':'','prompt_needs_script_fill':False},
                   {'shot_id':'s4','shot_state':'generate','status':'pending','dialogue_text':'','dialogue_mode':'none'},
               ]}
        with self.assertRaisesRegex(ValueError,'s1'):tools.require_filled_script(state,{'phase':'smoke'})
        state['script_stage']['status']='completed'
        with self.assertRaisesRegex(ValueError,'s1'):tools.require_filled_script(state,{'phase':'smoke'})
        tools.require_filled_script(state,{'phase':'batch','shot_ids':['s2']})
        with self.assertRaisesRegex(ValueError,'s3'):tools.require_filled_script(state,{'phase':'batch','shot_ids':['s3']})
        tools.require_filled_script(state,{'phase':'batch','shot_ids':['s4']})
        tools.require_filled_script(state,{'phase':'design'})
        with self.assertRaisesRegex(ValueError,'每批最多'):
            tools.require_script_batch(state,{'items':[{'shot_id':'s1','new_dialogue':'第一镜'}]},1,2)
        tools.require_script_batch(state,{'items':[{'shot_id':'s1','new_dialogue':'第一镜'},
                                                   {'shot_id':'s3','new_dialogue':'第三镜'}]},1,2)
        with self.assertRaisesRegex(ValueError,'最多包含 2'):
            tools.require_script_batch(state,{'items':[{'shot_id':str(index)} for index in range(3)]},0,2)

    def test_paid_submission_uses_xiaobai_provider_ledger(self):
        business=ROOT/'experiments/video-agent'
        if str(business) not in sys.path:sys.path.insert(0,str(business))
        from core import executor
        command=['updream','generate','video','--idempotency-key','demo','--wait']
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':'a'*32}), \
             patch('shared.provider.submit_and_wait',return_value={'ok':True}) as submit:
            result=executor._submit_media(command,'shot_01','primary',executor.default_updream_runner)
        self.assertTrue(result['ok']);submit.assert_called_once_with(
            command,'shot_01','primary',executor.default_updream_runner,continuation=None,take_input=None,unchanged=False,duplicate=False)
        pending={'code':'PROVIDER_PENDING','data':{'task_id':'task-existing'}}
        collecting={'code':'COLLECTION_FAILED','data':{'task_id':'task-existing'}}
        self.assertEqual(executor._durable_pending_task(pending),'task-existing')
        self.assertEqual(executor._durable_pending_task(collecting),'task-existing')
        self.assertIsNone(executor._durable_pending_task({'code':'TASK_FAILED','data':{'task_id':'task-old'}}))


if __name__=='__main__':unittest.main()
