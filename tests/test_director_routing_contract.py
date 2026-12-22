"""Inspect actual DSH prompt assembly and MCP registrations without calling a model."""
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
import mcp
import runtime
import tools


class DirectorRouting(unittest.TestCase):
    def test_plan_slots_distinguish_selected_tokens_from_display_labels(self):
        plan = next(tool for tool in tools.SCHEMAS if tool['name'] == 'plan_init')
        slots = plan['inputSchema']['properties']['slots']
        self.assertEqual(slots['type'], 'object')
        for text in (slots['description'], runtime.director_policy(),
                     (ROOT / 'dsh-worker/director.md').read_text()):
            for field in ('ref_token', 'char:角色ID#造型', 'research_img:图片ID', '展示名'):
                self.assertIn(field, text)
        for field in ('asset_id', 'asset_ids', 'adhoc', 'direct_use_verified'):
            self.assertIn(field, slots['description'])

    def test_unknown_parameter_identifies_position_without_echoing_untrusted_content(self):
        with self.assertRaises(ValueError) as caught:
            tools.validate('director_storyboard_a2a', {'action': 'create', 'unsafe-user-input': 'private-value'})
        reason = str(caught.exception)
        self.assertIn('director_storyboard_a2a 第 2 个顶层参数', reason)
        self.assertIn('brief', reason)
        self.assertIn('context', reason)
        self.assertNotIn('unsafe-user-input', reason)
        self.assertNotIn('private-value', reason)

    def test_analysis_creation_and_followup_parameters(self):
        from shared import video_analysis
        from shared.errors import OperationError
        policy = runtime.director_policy()
        for token in ('action=create、asset_id、user_confirmed=true', '解析问题写入 creative_goal',
                      'action=query、task_id、expected_revision、question', 'action=refine'):
            self.assertIn(token, policy)
        original = dict(action='create', asset_id='a'*32, user_confirmed=True, creative_goal='前后如何切换', max_shots=4)
        video_analysis.validate(original)
        for op in (dict(original, question='private'), dict(original, expected_revision=1),
                   dict(action='get'), dict(action='get', task_id='private')):
            with self.assertRaises(OperationError) as caught:
                video_analysis.validate(op)
            failure = caught.exception.failure
            self.assertEqual((failure.code, failure.phase), ('video_analysis_operation_invalid','video_analysis'))
            self.assertNotIn('private', str(failure))
            if op['action']=='create':
                self.assertIn('creative_goal', failure.guidance)

    def test_writer_routing_uses_actual_switch(self):
        for enabled in (0, 1):
            with patch.dict(os.environ, XIAOBAI_SCRIPT_WRITER_ENABLED=str(enabled)):
                text = runtime.director_policy()
                self.assertEqual('达到15秒' in text, bool(enabled))
                self.assertEqual('编剧已关闭' in text, not enabled)

    def test_script_batch_policy_matches_guard(self):
        state = {'video_shots': [{'shot_id': 'next', 'shot_state': 'generate'}]}
        single = {'items': [{'shot_id': 'current'}]}
        for limit in (1, 2, 7, 30):
            with self.subTest(limit=limit), patch.dict(os.environ, XIAOBAI_DSH_SCRIPT_PATCH_BATCH_SIZE=str(limit)):
                self.assertIn(f'每批最多 {limit} 个镜头', runtime.director_policy())
                with self.assertRaisesRegex(ValueError, f'最多包含 {limit}'):
                    tools.Tools.require_script_batch(state, {'items': [{}] * (limit + 1)}, 0, limit)
                if limit == 1:
                    tools.Tools.require_script_batch(state, single, 1, limit)
                else:
                    with self.assertRaisesRegex(ValueError, '多个镜头'):
                        tools.Tools.require_script_batch(state, single, 1, limit)
                tools.Tools.require_script_batch({}, single, 1, limit)

    def test_loaded_prompt_and_live_tool_contracts(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            root = Path(tmp)
            address = str(root / 'bridge')
            with patch.object(runtime, 'DATA', root), patch.object(runtime, 'DeepSeekHarness') as harness, \
                    patch.object(runtime, 'resolve_bundled_launch_args', return_value=()), \
                    patch.object(runtime, 'install_runtime_streams'), patch.object(runtime, 'setting', return_value='offline'), \
                    patch.dict(os.environ, DEEPSEEK_BASE_URL=''):
                worker = runtime.Runtime(root, address)
                worker.start()
                loaded = harness.call_args.kwargs['env']['DSH_SYSTEM_PROMPT']
                args = json.loads(worker.patch.read_text())[-1]['insert'][0]['config']['args']
                self.assertEqual(args, [str(ROOT / 'dsh-worker/mcp.py'), address])
            with mcp.Bridge(address, mcp.Handler), socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(address)
                client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n')
                with client.makefile('rb') as reader:
                    registered = json.loads(reader.readline(mcp.LIMIT))['result']['tools']
        guide = (ROOT / 'dsh-worker/director.md').read_text()
        self.assertEqual(loaded, runtime.director_policy() + '\n' + tools.template_original.policy() + '\n' + guide)
        for detail in ("model_outcome_unknown", "具体原因", "重复计费", "不要直接邀请重试"):
            self.assertIn(detail, loaded)
        self.assertEqual('deliver_original' in tools.BY_NAME, tools.template_original.enabled())
        self.assertEqual('original_blueprint_id' in tools.BY_NAME['ask_user']['properties'], tools.template_original.enabled())
        self.assertIn('沿用 refresh_spec 的 gate_type、media_modality、selection_mode，换批时省略 run_id，由服务端继承', loaded)
        self.assertIn('固定模板省略 script_shots', loaded)
        for detail in ('payload.source_refs', 'plan_update', 'media_estimate_cost', 'media_validate'):
            self.assertIn(detail, loaded)
        self.assertLess(len(guide.encode()), 12 * 1024)
        blob = json.dumps(registered, ensure_ascii=False, separators=(',', ':'))
        self.assertLessEqual(len(blob.encode()), 24 * 1024)
        by_name = {item['name']:item for item in registered}
        self.assertEqual(len(by_name), len(registered))
        self.assertEqual({name:row['inputSchema'] for name,row in by_name.items()}, tools.BY_NAME)
        for token in re.findall(r'`([a-z][a-z0-9_]+)`', guide):
            self.assertIn(token, blob)
        for name in ('catalog_search','catalog_get','image_search','reference_discover','ask_user',
                     'reference_analyze','video_analysis_a2a','script_writer_a2a','director_storyboard_a2a',
                     'plan_init','plan_patch','extract_qc','request_approval','run_generation','post_assemble','video_read'):
            self.assertIn(name, by_name)
            self.assertRegex(guide, r'\b' + name + r'\b')
        for invalid in ('extract_qc_sheet','plan_patch_stage','entity_types'):
            self.assertNotIn(invalid, loaded)
        for pattern in ('任一轮.*catalog_search.*当轮立即.*catalog_get','库内单角色.*外部原片.*reference_discover',
                        '纯原创勿无关搜视频','官方立绘.*image_search.*社区拟人.*reference_discover.*视觉锚点',
                        '视频候选.*立即发视频卡','cast_assets.*slots.*媒体令牌','extract_qc.*80 字.*停下等待',
                        'L0 异常.*不得自动改方案.*video_read','跨画风.*换装.*source_refs.*不豁免多外角定妆'):
            self.assertRegex(guide, pattern)
        props = {name:spec['properties'] for name,spec in tools.BY_NAME.items()}
        self.assertRegex(by_name['director_storyboard_a2a']['description'], 'create.*brief.*context.*编剧稿.*省略 context')
        brief = props['script_writer_a2a']['brief']['description']
        for token in ('intent', 'production_mode', 'needs_storyboard', 'must_keep', 'must_avoid',
                      'locked_dialogue', 'slot_id', 'text', 'delivery'):
            self.assertIn(token, brief)
        self.assertRegex(guide, 'must_keep.*站位.*动作方向.*先后')
        spec = props['script_writer_a2a']['video_specs']
        self.assertFalse(spec['additionalProperties'])
        self.assertEqual({k: v['type'] for k, v in spec['properties'].items()},
                         dict(duration_sec='number', aspect_ratio='string', target_style='string',
                              tone='string', enable_audio='boolean', needs_storyboard='boolean'))
        self.assertEqual(spec['properties']['duration_sec']['exclusiveMinimum'], 0)
        self.assertRegex(guide, r'to_video.*video_specs.*duration_sec.*aspect_ratio')
        for text in (guide, by_name['ask_user']['description']):
            self.assertRegex(text, 'design_review.*单张也用 selection_mode=multi.*ref_token=design:编号.*禁用 asset:')
        self.assertIn('禁传 cover_ref_token', guide)
        self.assertIn('禁止传 cover_ref_token', by_name['ask_user']['description'])
        self.assertNotIn('cover_ref_token', props['ask_user']['options']['items']['properties'])
        self.assertIn('types', props['catalog_search'])
        self.assertIn('style', props['catalog_get']['type']['enum'])
        self.assertIn('重置 page=1', props['image_search']['page']['description'])
        self.assertIn('direct_use_verified', props['plan_init']['slots']['description'])
        self.assertRegex(props['plan_init']['slots']['description'], '勿用数组.*主角:.*adhoc:true')
        self.assertIn('slots={主角:{name,adhoc:true,appearance}}', guide)
        with self.assertRaisesRegex(ValueError, 'slots 类型无效'):
            tools.validate('plan_init', dict(topic='原创', blueprint='free_create', slots=[]))
        self.assertRegex(guide, 'adhoc:true.*add_ref_image.*绑定镜头.*确认剧本')
        self.assertRegex(by_name['plan_patch']['description'], 'stage=add_ref_image.*prompt.*bind_to_shots')
        self.assertIn('shot_ids 用 design_id', by_name['request_approval']['description'])
        self.assertNotIn('model', props['director_storyboard_a2a'])
        for name, terms in {'ask_user':('cover_ref_token','默认 image/multi'),
                            'reference_discover':('character','bilibili'),
                            'plan_patch':('allow_raw_research_characters','不免多外角定妆','char:', '21:9')}.items():
            for term in terms:
                self.assertIn(term, by_name[name]['description'])


if __name__ == '__main__':
    unittest.main()
