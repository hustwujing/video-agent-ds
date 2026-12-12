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
save_run_state({'schema_version':'video_agent.run_state/v2','shooting_ruleset':SHOOTING_RULESET,
 'run_id':args['run'],'plan_version':1,'billing_scope_version':7,'sound_mode':'纯音乐后期贴回',
 'blueprint_title':'雨后城市','video_shots':[],'design_image_stage':[],'post_assembly':{},
 'post_outputs':[{'output_video':args['clip'],'duration_sec':1.5,'audit_refs':[]}]})
print('{}')
''')

    def execute(self, code, **extra):
        source = 'import json,sys\nargs=json.loads(sys.argv[1])\n' + code
        result = subprocess.run([sys.executable, '-c', source,
                                 json.dumps({'run': self.run, 'clip': str(self.clip), **extra})],
                                env=self.env, capture_output=True, text=True, timeout=40)
        self.assertEqual(result.returncode, 0, result.stderr[-4000:])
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
