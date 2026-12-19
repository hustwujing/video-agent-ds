"""Actual local FFmpeg preparation with explicit model/ASR substitutes."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'experiments/video-agent'))
from core import web_research


class VideoAnalysisPreparation(unittest.TestCase):
    def setUp(self):
        base = ROOT/'.data/source-review/analysis-preparation'
        base.mkdir(parents=True,exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=base);self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.video = self.root/'source.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=blue:s=160x120:r=10',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=16000','-t','2','-c:v','libx264',
            '-pix_fmt','yuv420p','-c:a','aac',str(self.video)],check=True,capture_output=True,timeout=15)
        upload = {'kind':'video','local_path':str(self.video),'filename':'source.mp4','upload_id':'owned',
                  'duration_sec':2,'width':160,'height':120}
        replacement = patch.object(web_research,'get_upload',return_value=upload)
        replacement.start();self.addCleanup(replacement.stop)

    def test_preparation_crops_uploaded_window_before_any_model(self):
        with patch.object(web_research,'_default_vlm_decompose',side_effect=AssertionError('model during preparation')):
            prepared = web_research.prepare_reference_source('upload:owned',start_sec=.5,end_sec=1.5)
        self.assertEqual(prepared['analyzed_window'],[.5,1.5])
        self.assertEqual(prepared['original_duration_sec'],2)
        self.assertNotEqual(Path(prepared['video_path']),self.video)
        probe = web_research._probe_reference_video(Path(prepared['video_path']))
        self.assertAlmostEqual(probe['duration_sec'],1,delta=.25)
        with self.assertRaises(ValueError):web_research.prepare_reference_source('upload:owned',start_sec=1,end_sec=4)

    def test_frozen_preparation_keeps_full_asr_and_absolute_original_evidence(self):
        prepared = web_research.prepare_reference_source('upload:owned',start_sec=.5,end_sec=1.5)
        transcript = '原片对白。'*80
        asr = lambda _: {'ok':True,'text':transcript,'segments':[{'start':0,'end':.8,'text':transcript}]}
        observed = {'shots':[{'shot_id':'original_1','start_sec':0,'end_sec':.8,'motion_primitive':'原片动作'}]}
        def model(video,sprite,prompt,meta):
            self.assertIn('关注动作',prompt)
            self.assertEqual(Path(video),Path(prepared['video_path']))
            return observed,'owned-substitute'
        research = self.root/'research'
        with patch.object(web_research,'prepare_reference_source',side_effect=AssertionError('source refetched')),\
                patch.object(web_research,'extract_run_style_frame',return_value=None),\
                patch.object(web_research,'load_shared_assets',return_value={}),\
                patch.object(web_research,'RESEARCH_DIR',research):
            result = web_research.analyze_confirmed_reference('upload:owned',True,prepared=prepared,
                profile='关注动作',vlm_analyzer=model,asr_runner=asr)
        artifact = json.loads((research/(result['research_ref_id']+'.analysis.json')).read_text())
        self.assertEqual(artifact['asr_full_transcript'],transcript)
        self.assertEqual(artifact['asr_segments'][0]['start'],.5)
        self.assertEqual(artifact['observed_shots'][0]['start_sec'],.5)
        self.assertEqual(artifact['observed_shots'][0]['end_sec'],1.3)
        self.assertEqual(artifact['observed_shots'][0]['shot_id'],'original_1')


if __name__ == '__main__':unittest.main()
