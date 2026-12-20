"""Owned media and real CLI checks for missing planned post audio."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import check_post_audio_expectation as fixtures


class PostAudioAvailability(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PostAudioExpectation()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        if type(self) is PostAudioAvailability and self._testMethodName.startswith("test_"):
            fixtures.observe(self, self.fixture)
        self.root = self.fixture.root
        preset = {'preset_id': 'edit_documentary_test', 'name': '山间纪录短片',
                  'duration_align_mode': '保留生成原时长', 'burn_subtitles': False,
                  'burn_sfx': True, 'audio_mix': {'mix_rule': '等音量叠加', 'loudnorm_lufs': None},
                  'transition_policy': {'opening': '硬切', 'middle_default': '硬切', 'ending': '硬切'}}
        (self.root / 'templates/shared_assets/editing_presets.json').write_text(json.dumps({'presets': [preset]}))
        self.fixture.execute('''
from core.orchestrator import load_run_state,save_run_state
state=load_run_state(args['run'])
state.update(editing_preset_id='edit_documentary_test',aspect_ratio='4:3',resolution='480p',
 video_shots=[{'shot_id':'mountain','shot_state':'reuse_clean','source_clip_local':args['clip'],
 'duration_sec':1.5,'timeline_start_ms':0,'timeline_end_ms':1500}],
 post_assembly={'duration_align_mode':'保留生成原时长','audio_mix_rule':'等音量叠加',
 'aligned_audio_track':{'local_path':str(__import__('pathlib').Path(args['clip']).with_name('score.wav'))},
 'sfx_cues':[{'asset_id':'forest','at_shot_id':'mountain','offset_ms':100},
 {'asset_id':'unused','at_shot_id':'skipped','offset_ms':100}]})
save_run_state(state)
print('{}')
''')

    def execute(self, code, **args):
        return self.fixture.execute(code, **args)

    def preflight(self, names=()):
        index = self.root / 'audio-index.json'
        index.write_text(json.dumps(list(names)))
        return self.execute('''
from core.post_audio import preflight
print(json.dumps(preflight(args['run'],args['index'])))
''', index=str(index))

    def test_real_assembly_exposes_missing_bgm_and_active_sfx(self):
        result = self.execute('''
from core.post_assemble import post_assemble
print(json.dumps(post_assemble(args['run'],profile_resolution='480p')))
''')
        self.assertEqual(result['audio_availability']['warning_codes'], ['post_bgm_missing', 'post_sfx_missing'])
        self.assertEqual(result['audio_availability']['sfx_missing'], 1)
        self.assertFalse(result['bgm_applied'])
        self.assertEqual(len(result['sfx_cues_skipped']), 1)
        self.assertTrue(any('背景音乐' in item for item in result['warnings']))
        self.assertTrue(any('音效' in item for item in result['warnings']))
        self.assertTrue(Path(result['output_video']).is_file())

    def test_manifest_is_authoritative_even_without_local_download(self):
        name = f'runs/{self.fixture.run}/score.wav'
        self.assertTrue(self.preflight()['bgm_missing'])
        present = self.preflight([name])
        self.assertFalse(present['bgm_missing'])
        self.assertEqual(present['sfx_missing'], 1)
        (self.fixture.run_root / 'score.wav').write_bytes(b'stale local file')
        self.assertTrue(self.preflight()['bgm_missing'], 'stale local file bypassed authoritative manifest')

    def test_no_plan_and_disabled_sfx_are_not_missing_audio(self):
        presets = self.root / 'templates/shared_assets/editing_presets.json'
        data = json.loads(presets.read_text()); data['presets'][0]['burn_sfx'] = False
        presets.write_text(json.dumps(data))
        self.execute('''
from core.orchestrator import load_run_state,save_run_state
state=load_run_state(args['run']);state['post_assembly'].pop('aligned_audio_track')
save_run_state(state)
print('{}')
''')
        result = self.preflight()
        self.assertFalse(result['bgm_expected'])
        self.assertEqual(result['sfx_expected'], 0)
        self.assertEqual(result['warnings'], [])

    def test_available_audio_reaches_real_mix_and_persistent_report(self):
        # Probe media content, not filename suffix, and require audible output.
        tone = self.fixture.run_root / 'forest.data'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=987:duration=1.5', '-f', 'wav', str(tone)],
                       capture_output=True, check=True, timeout=15)
        for mode in ('bgm', 'sfx', 'muted_bgm', 'ducked_bgm'):
            with self.subTest(mode=mode):
                presets = self.root / 'templates/shared_assets/editing_presets.json'
                data = json.loads(presets.read_text())
                data['presets'][0]['audio_mix'].update(
                    mix_rule={'muted_bgm': '静音原视频声音', 'ducked_bgm': '人声压低背景音'}.get(mode, '等音量叠加'),
                    ducking_db=12)
                presets.write_text(json.dumps(data))
                result = self.execute('''
from core.orchestrator import load_run_state,save_run_state
state=load_run_state(args['run']);pa=state['post_assembly']
pa['aligned_audio_track']={'local_path':args['tone']} if args['mode']!='sfx' else None
pa['sfx_cues']=[] if args['mode']!='sfx' else [{'asset_id':'forest','at_shot_id':'mountain',
 'offset_ms':100,'local_path':args['tone']}]
save_run_state(state)
from pathlib import Path
from core.post_assemble import post_assemble,_audio_has_audible_signal
report=post_assemble(args['run'],profile_resolution='480p')
print(json.dumps({'report':report,'saved':load_run_state(args['run'])['post_outputs'][-1],
 'audible':_audio_has_audible_signal(Path(report['output_video']))}))
''', tone=str(tone), mode=mode)
                self.assertEqual(result['report']['audio_availability']['warning_codes'], [])
                self.assertEqual(result['report']['bgm_applied'], mode != 'sfx')
                self.assertEqual(result['report']['bgm_segments_used'], [])
                self.assertEqual(result['saved']['bgm_applied'], mode != 'sfx')
                self.assertEqual(len(result['report']['sfx_cues_applied']), int(mode == 'sfx'))
                self.assertTrue(result['audible'], 'available audio was silently dropped from the mix')
                self.assertEqual(result['saved']['audio_availability'], result['report']['audio_availability'])

    def test_bounds_and_catalog_fallback_do_not_leak_paths(self):
        result = self.execute('''
from pathlib import Path
from core.post_audio import resolve_audio
from core.orchestrator import load_run_state
from shared.post_audio import MAX_AUDIO_ITEMS,input_paths
state=load_run_state(args['run'])
pa=state['post_assembly'];pa['sfx_cues'][0]['local_path']='/etc/hosts'
report,_,cues=resolve_audio(state,{'preset_id':'documentary'}, {'forest':{'local_path':args['clip']}})
pa['sfx_cues']=[{}]*(MAX_AUDIO_ITEMS+1)
try: input_paths(state)
except ValueError: rejected=True
else: rejected=False
print(json.dumps({'report':report,'selected':str(cues[0][1]),'rejected':rejected}))
''')
        self.assertEqual(result['selected'], str(self.fixture.clip))
        self.assertEqual(result['report']['sfx_missing'], 0)
        self.assertNotIn(str(self.root), json.dumps(result['report']))
        self.assertTrue(result['rejected'])

    def test_pinned_material_symlink_allows_only_the_granted_package(self):
        from shared.settings import DATA
        folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='post-audio-exact-')
        self.addCleanup(folder.cleanup)
        cache = Path(folder.name)
        packages = cache / 'process-123-abcdef123456/packages'
        granted = packages / '1' / ('1-' + 'a' * 64)
        ungranted = packages / '2' / ('1-' + 'b' * 64)
        for path in (granted, ungranted):
            path.mkdir(parents=True); (path / 'audio.bin').write_bytes(b'file presence only')
        view = self.root / 'templates/blueprints/forest'; view.parent.mkdir()
        view.symlink_to(granted, target_is_directory=True)
        self.fixture.env.update(XIAOBAI_LIBRARY_CACHE_ROOT=str(cache),
                                VIDEO_AGENT_ALLOWED_MATERIAL_ROOTS=str(granted))
        result = self.execute('''
from pathlib import Path
from core.post_audio import file_available
print(json.dumps({'granted':file_available(Path(args['view'])/'audio.bin'),
 'ungranted':file_available(Path(args['other'])/'audio.bin'),
 'directory':file_available(Path(args['view']))}))
''', view=str(view), other=str(ungranted))
        self.assertEqual(result, {'granted': True, 'ungranted': False, 'directory': False})


if __name__ == '__main__': unittest.main(verbosity=2)
