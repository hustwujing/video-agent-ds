"""Persist post-audio requirements across real processes and inspect owned media."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from shared.settings import DATA, ROOT
from scripts.real_machine_hooks import DirectToolEvidence


# Only direct calls from the controlled script, never matching source text.
OBSERVE = '''
_seen = []
def _record(frame, event, arg):
    if event == 'call' and frame.f_back and frame.f_back.f_code.co_filename == '<string>':
        module = frame.f_globals.get('__name__')
        if module in ('core.post_audio','core.orchestrator','core.video_read','core.post_assemble','shared.post_audio'):
            if len(_seen) >= 32:
                raise RuntimeError('Audio probe exceeded scope')
            _seen.append(frame.f_code.co_name)
sys.setprofile(_record)
'''
REPORT = '''
sys.setprofile(None)
print(json.dumps(dict(run=args['run'], calls=_seen)),file=sys.stderr)
'''


def observe(case, fixture):
    expected, outputs, reports = {
        'test_explicit_silence_survives_reload_and_required_audio_still_fails':
            (['run_tech_audit','patch_run_stage','run_tech_audit','read_video','patch_run_stage','run_tech_audit'],1,1),
        'test_invalid_and_partial_batch_never_persist': (['patch_run_stage']*6,1,0),
        'test_real_assembly_exposes_missing_bgm_and_active_sfx': (['save_run_state','post_assemble'],2,0),
        'test_manifest_is_authoritative_even_without_local_download': (['save_run_state']+['preflight']*3,1,0),
        'test_no_plan_and_disabled_sfx_are_not_missing_audio': (['save_run_state']*2+['preflight'],1,0),
        'test_available_audio_reaches_real_mix_and_persistent_report': (['save_run_state']+['post_assemble']*4,5,0),
        'test_bounds_and_catalog_fallback_do_not_leak_paths': (['save_run_state','resolve_audio'],1,0),
        'test_pinned_material_symlink_allows_only_the_granted_package': (['save_run_state','file_available'],1,0),
        'test_configured_model_and_technical_only_scope_survive_persistence': (['patch_run_stage']+['read_video']*2,1,2),
        'test_audio_scope_requires_meaningful_transcription': (['patch_run_stage']+['read_video']*4,1,4),
    }[case._testMethodName]
    fixture.trace = case.enterContext(DirectToolEvidence(case._testMethodName, {'run_id':fixture.run}))
    fixture.expected = expected
    fixture.records = []

    def route():
        case.assertEqual([c['name'] for c in fixture.trace.calls], expected)
        for op, record in zip(expected, fixture.records, strict=True):
            case.assertEqual(record['calls'].count(op), 3 if op=='file_available' else 1)
        return dict(matched_count=len(fixture.records))

    def identity():
        case.assertEqual({r['run'] for r in fixture.records}, {fixture.run})
        case.assertEqual(fixture.run_root.parent.parent.name, fixture.owner)
        return dict(matched_count=len(fixture.records))

    def unique():
        state = json.loads((fixture.run_root / 'run_state.json').read_text())
        case.assertEqual(state['run_id'], fixture.run)
        case.assertEqual(len(state['post_outputs']), outputs)
        ids = [r['report_id'] for r in state.get('qc_reports', [])]
        case.assertEqual(len(ids), reports)
        case.assertEqual(len(set(ids)), reports)
        case.assertEqual(state['billing_scope_version'], 7)
        return dict(result_count=outputs, resource_count=reports)

    def verify():
        fixture.trace.assertion('dedicated_tools_first', route)
        fixture.trace.assertion('original_identity_preserved', identity)
        fixture.trace.assertion('no_duplicate_side_effects', unique)
    case.addCleanup(verify)


class PostAudioExpectation(unittest.TestCase):
    def setUp(self):
        (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='post-audio-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        templates = self.root / 'templates'
        for name, value in {'shared_assets/styles.json': {'styles': []},
                            'shared_assets/subtitles.json': {'styles': []},
                            'shared_assets/audio_sfx.json': {'items': []},
                            'shared_assets/editing_presets.json': {'presets': []},
                            'platform/model_adapter_policy.json': {}}.items():
            path = templates / name; path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        self.owner = uuid.uuid4().hex
        self.run = 'audio_' + uuid.uuid4().hex
        self.run_root = self.root / 'workspaces' / self.owner / 'runs' / self.run
        self.run_root.mkdir(parents=True)
        self.clip = self.run_root / 'silent.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=128x96:rate=12:duration=1.5', '-f', 'lavfi', '-i',
                        'anullsrc=r=48000:cl=stereo:d=1.5', '-c:v', 'libx264', '-threads', '1',
                        '-preset', 'ultrafast', '-c:a', 'aac', '-shortest', str(self.clip)],
                       capture_output=True, check=True, timeout=20)
        self.env = {**os.environ, 'VIDEO_AGENT_OWNER_ID': self.owner,
                    'VIDEO_AGENT_WORKSPACES_DIR': str(self.root / 'workspaces'),
                    'VIDEO_AGENT_TEMPLATES_ROOT': str(templates), 'TMPDIR': str(self.root),
                    'PYTHONPATH': os.pathsep.join((str(ROOT), str(ROOT / 'experiments/video-agent')))}
        self.execute('''
from core.orchestrator import SHOOTING_RULESET,save_run_state
save_run_state({'schema_version':'video_agent.run_state/v6','shooting_ruleset':SHOOTING_RULESET,
 'run_id':args['run'],'plan_version':1,'billing_scope_version':7,'sound_mode':'纯音乐后期贴回',
 'blueprint_title':'雨后城市','video_shots':[],'design_image_stage':[],'post_assembly':{},
 'post_outputs':[{'output_video':args['clip'],'duration_sec':1.5,'audit_refs':[]}]})
print('{}')
''')

        if self._testMethodName.startswith('test_'):
            observe(self, self)

    def execute(self, code, **extra):
        if not hasattr(self, 'trace'):
            return self.run_script(code, extra)
        name = self.expected[len(self.records)]
        return self.trace.call(name, lambda: self.run_script(OBSERVE+code+REPORT, extra),
                               lambda _: dict(result_category='observed_call', result_count=len(self.records[-1]['calls'])))

    def run_script(self, code, extra):
        source = 'import json,sys\nargs=json.loads(sys.argv[1])\n' + code
        result = subprocess.run([sys.executable, '-c', source,
                                 json.dumps({'run': self.run, 'clip': str(self.clip), **extra})],
                                env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr[-4000:])
        if hasattr(self, 'trace'):
            self.assertLess(len(result.stderr.encode()), 4096)
            record = json.loads(result.stderr)
            self.assertEqual(record['run'], self.run)
            self.assertIn(self.expected[len(self.records)], record['calls'])
            self.records.append(record)
        return json.loads(result.stdout)

    def patch(self, payload):
        return self.execute('''
from core.orchestrator import patch_run_stage
print(json.dumps(patch_run_stage(args['run'],'post_audio',args['payload'])))
''', payload=payload)

    def audit(self):
        return self.execute('''
from core.video_read import _resolve_video_target,_build_audit_prompt,_build_decision_questions,run_tech_audit
path,context=_resolve_video_target(args['run'],'post_output')
tech=run_tech_audit(path,expect_audio=context['expect_audio'])
questions,_=_build_decision_questions(context,tech,None)
print(json.dumps({'context':context,'tech':tech,'prompt':_build_audit_prompt('qc_audit',context,tech,None),
 'decision':questions['verdict']['instructions']}))
''')

    def test_explicit_silence_survives_reload_and_required_audio_still_fails(self):
        original = self.audit()
        self.assertTrue(original['tech']['blockers'], 'missing music was silently excused')
        changed = self.patch({'expect_audio': False})
        self.assertEqual(changed['plan_version'], 2)
        self.assertEqual(changed['billing_scope_version'], 7)
        self.assertEqual(changed['sound_mode'], '纯音乐后期贴回')
        result = self.audit()
        self.assertFalse(result['context']['expect_audio'])
        self.assertFalse(result['context']['expect_speech'])
        self.assertEqual(result['tech']['blockers'], [])
        self.assertTrue(result['tech']['is_silent_audio'])
        self.assertIn('允许无声成片', result['prompt'])
        self.assertIn('允许无声成片', result['decision'])
        report = self.execute('''
from core.video_read import read_video
from core.orchestrator import build_working_memory
report=read_video('post_output',args['run'],offline_fallback=True)
print(json.dumps({'report':report,'memory':build_working_memory(args['run'])}))
''')
        self.assertEqual(report['report']['audio_expectation'], {
            'expect_audio': False, 'expect_speech': False,
            'source': 'post_assembly.expect_audio', 'plan_version': 2})
        self.assertFalse(report['memory']['post_audio_expectation'])
        self.assertFalse(report['report']['passed'], 'offline technical checks cannot prove visual quality')
        self.assertEqual(report['report']['tech_checks']['blockers'], [])
        self.patch({'expect_audio': True})
        self.assertTrue(self.audit()['tech']['blockers'])

    def test_invalid_and_partial_batch_never_persist(self):
        self.patch({'expect_audio': False})
        path = self.run_root / 'run_state.json'; original = path.read_bytes()
        for payload in ({}, {'expect_audio': 'false'}, {'expect_audio': 0},
                        {'expect_audio': None}, {'expect_audio': False, 'unknown': True}):
            with self.subTest(payload=payload):
                result = self.execute('''
from core.orchestrator import patch_run_stage
try:
 patch_run_stage(args['run'],'batch',{'operations':[
  {'stage':'post_audio','payload':{'expect_audio':True}},
  {'stage':'post_audio','payload':args['payload']}]})
except ValueError: print(json.dumps({'rejected':True}))
else: print(json.dumps({'rejected':False}))
''', payload=payload)
                self.assertTrue(result['rejected'])
                self.assertEqual(path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main(verbosity=2)
