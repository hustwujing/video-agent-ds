"""Exercise local media tools with no provider credentials, process or HTTP fallback."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import loader, media_ops, orchestrator
from scripts.real_machine_hooks import DirectToolEvidence

EXPECTED_ERRORS = []


class ProviderAssetDiagnostics(unittest.TestCase):
    def setUp(self):
        folder = ROOT / '.data/tmp'
        folder.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=folder)))
        self.runs = self.root / 'runs'
        self.runs.mkdir()
        for module in (loader, orchestrator):
            self.enterContext(patch.object(module, 'RUNS_ROOT', self.runs))
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for exe in ('ffmpeg','ffprobe'):
            (self.bin / exe).symlink_to(shutil.which(exe))
        self.enterContext(patch.dict(os.environ, {'PATH':str(self.bin),'HOME':str(self.root)}, clear=True))
        self.enterContext(patch('urllib.request.urlopen', side_effect=AssertionError('unexpected network')))
        self.calls = []
        run = subprocess.run

        def local(command, **kwargs):
            self.assertIn(command[0], ('ffmpeg','ffprobe'))
            self.assertNotIn('private-invalid', str(command))
            self.calls.append(command[0])
            return run(command, **kwargs)

        self.enterContext(patch.object(subprocess, 'run', side_effect=local))
        self.state = dict(schema_version=orchestrator.RUN_STATE_SCHEMA, shooting_ruleset=orchestrator.SHOOTING_RULESET,
                          run_id='local', design_image_stage=[], video_shots=[])
        self.secret = 'https://private-invalid.example/hidden'
        self.cache = self.runs / 'upload_cache.json'
        self.cache.write_text('not a valid cache')

    def generate(self, name, source):
        path = self.runs / name
        subprocess.run(['ffmpeg','-v','error','-threads','1','-filter_threads','1','-f','lavfi',
                        '-i',source,'-t','0.2','-threads','1',str(path)], timeout=10, check=True)
        return str(path)

    def test_no_remote_upload_or_reconciliation_entry(self):
        self.assertFalse(hasattr(media_ops, 'upload_asset_cached'))
        self.assertFalse(hasattr(media_ops, '_recover_uploaded_asset'))
        with self.assertRaises((TypeError, ValueError)):
            media_ops.preprocess_run_media('missing', upload=True)
        self.assertEqual(self.calls, [])

    def test_real_local_references_and_missing_originals(self):
        image = self.generate('original.png','color=blue:s=320x320:r=1')
        video = self.generate('clip.mp4','color=blue:s=320x320:r=5')
        audio = self.generate('voice.wav','sine=frequency=1000')
        originals = {path:sha256(Path(path).read_bytes()).digest() for path in (image,video,audio)}
        self.state['video_shots'] = [
            dict(shot_id='available', shot_state='generate', source_clip_local=video,
                 preprocess_actions=dict(min_ref_video_pixels=0),
                 ref_images=[dict(local_path=image,uploaded_url=self.secret)], ref_audios=[dict(local_path=audio)]),
            dict(shot_id='missing',shot_state='generate',uploaded_clip_url=self.secret,
                 ref_images=[dict(uploaded_url=self.secret)],ref_audios=[dict(cloud_asset_id=self.secret)])]
        orchestrator.save_run_state(self.state)
        self.calls.clear()
        with DirectToolEvidence(self._testMethodName, {'job_id':'owned-local-materials'}) as evidence:
            report = evidence.call('media.preprocess',lambda:media_ops.preprocess_run_media('local'),
                lambda result:dict(result_category='partial',result_count=len(result['missing_local_assets'])))
            self.assertNotIn('private-invalid',json.dumps(report))
            self.assertEqual([len(report[key]) for key in ('images','videos','audios')], [1,1,1])
            self.assertEqual(report['audios'][0]['duration_sec'], 0.2)
            self.assertEqual([item['asset'] for item in report['missing_local_assets']],['video','image','audio'])
            self.assertEqual(orchestrator.load_run_state('local')['video_shots'][1],self.state['video_shots'][1])

            def verify_calls():
                self.assertIn('ffprobe', self.calls)
                self.assertEqual(self.cache.read_text(),'not a valid cache')
                self.assertEqual([c['name'] for c in evidence.calls], ['media.preprocess'])
                return dict(resource_count=len(self.calls),submit_count=0)

            def verify_identity():
                for name,digest in originals.items():
                    self.assertEqual(sha256(Path(name).read_bytes()).digest(), digest)
                return dict(matched_count=len(originals), expected_count=3)

            evidence.assertion('dedicated_tools_first',verify_calls)
            evidence.assertion('no_duplicate_side_effects',verify_calls)
            evidence.assertion('original_identity_preserved',verify_identity)

    def test_qc_never_substitutes_a_missing_image(self):
        image = self.generate('design.png','color=blue:s=320x320:r=1')
        self.state.update(bound_characters=[dict(selected_view_local=image)],
            design_image_stage=[dict(design_id='design',local_path=image,ref_images=[dict(uploaded_url=self.secret)])])
        orchestrator.save_run_state(self.state)
        sheet = media_ops.extract_qc_sheet('local')
        self.assertIn('refs=0+gen',sheet['rows'][0])
        self.assertEqual(sheet['missing_local_assets'],[{'design_id':'design','asset':'image'}])
        self.assertNotIn('private-invalid',json.dumps(sheet))


if __name__ == '__main__':
    unittest.main()
