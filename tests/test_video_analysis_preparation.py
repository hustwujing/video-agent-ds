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
from scripts.real_machine_hooks import DirectToolEvidence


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

        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':self.root.name}))
        self.paths = []
        self.sources = []
        self.outputs = []
        self.source_calls = []
        self.models = []
        for name in ('prepare_reference_source','analyze_confirmed_reference'):
            self.enterContext(patch.object(web_research,name,self.observe(name)))

    def observe(self,name):
        original = getattr(web_research,name)
        def invoke(ref,*args,**kwargs):
            self.paths.append(name)
            self.sources.append(ref)
            def summarize(value):
                if value.get('status') == 'metadata_only_cannot_watch':
                    return {'result_category':'input_required','result_count':0}
                if name == 'prepare_reference_source':
                    self.outputs.append((Path(value['video_path']),kwargs['start_sec'],kwargs['end_sec']))
                    self.assertEqual(value['analyzed_window'],[kwargs['start_sec'],kwargs['end_sec']])
                return {'result_category':'observed','result_count':1}
            def failure(error):
                if not isinstance(error,ValueError):
                    raise error
                return {'error_code':'window_unavailable','error_phase':'media_preparation',
                        'side_effect_state':'none','reason':'requested_range_unavailable','data':{'result_count':0}}
            return self.evidence.call(name,lambda:original(ref,*args,**kwargs),summarize,
                                      failure=failure,injection_point=self._testMethodName)
        return invoke

    def tearDown(self):
        prepared, unique, source, fetches, models = {
            'test_preparation_crops_uploaded_window_before_any_model':(2,1,'upload:owned',0,0),
            'test_long_refinement_keeps_every_window_focus_and_model_bounds':(1,1,'upload:owned',0,2),
            'test_frozen_preparation_keeps_full_asr_and_absolute_original_evidence':(1,1,'upload:owned',0,1),
            'test_external_fractional_windows_are_cropped_and_cached_independently':(6,4,'ref_owned',4,0),
            'test_uploaded_subsecond_windows_do_not_extend_or_overwrite_previous_media':(2,2,'upload:owned',0,0),
            'test_dash_windows_with_separate_audio_preserve_requested_frames':(3,2,'ref_dash',6,0),
            'test_unavailable_window_leaves_no_cache_or_gallery_substitution':(1,0,'ref_short',1,0),
        }[self._testMethodName]

        def route():
            self.assertEqual(self.paths,['prepare_reference_source']*prepared+['analyze_confirmed_reference']*int(bool(models)))
            return {'matched_count':len(self.paths),'expected_count':prepared+int(bool(models))}

        def duplicate():
            self.assertEqual(len(set(path for path,_,_ in self.outputs)),unique)
            self.assertEqual(len(self.source_calls),fetches)
            self.assertEqual(len(self.models),models)
            return {'submit_count':len(self.source_calls)+len(self.models),'expected_count':fetches+models}

        def identity():
            self.assertEqual(self.sources,[source]*(prepared+int(bool(models))))
            by_path = {}
            for path,first,last in self.outputs:
                self.assertTrue(path.resolve().is_relative_to(self.root) and path.is_file())
                self.assertEqual(by_path.setdefault(path,(first,last)),(first,last))
            return {'matched_count':len(self.sources),'expected_count':prepared+int(bool(models))}

        self.evidence.assertion('dedicated_tools_first',route)
        self.evidence.assertion('no_duplicate_side_effects',duplicate)
        self.evidence.assertion('original_identity_preserved',identity)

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
            self.models.append(video)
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

    def test_long_refinement_keeps_every_window_focus_and_model_bounds(self):
        from shared.video_analysis_facts import project
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',
            "color=c=red:s=160x90:r=5:d=43,drawbox=c=blue:t=fill:enable='gte(t,22)'",
            '-c:v','libx264','-threads','1',str(self.video)],capture_output=True,check=True,timeout=15)
        prepared = web_research.prepare_reference_source('upload:owned',start_sec=2,end_sec=42)
        scope = dict(model='paiwo-v7',min_sec=3,max_sec=60)
        def model(grid,prompt,*args,**kwargs):
            self.models.append(grid.name)
            self.assertIn('抬手时机',prompt)
            self.assertIn('关注动作',prompt)
            first = '第 1/2 段' in prompt
            self.assertEqual(first,grid.name=='seg_00.jpg')
            frames = kwargs['temporal_frames']
            self.assertEqual(len(frames), 6)
            self.assertEqual(len({label for label, path in frames if path.is_file()}), 6)
            pixels = subprocess.run(['ffmpeg','-v','error','-i',str(grid),'-vf','scale=3:2',
                '-pix_fmt','rgb24','-threads','1','-f','rawvideo','-'],capture_output=True,
                timeout=10,check=True).stdout
            self.assertEqual(len(pixels),18)
            self.assertGreater(min(pixels[(0 if first else 2)::3]),200)
            title = '抬手' if first else '挥手'
            return {'audio_profile':'silent' if first else 'dialogue_driven','staging_layout':'门在画左',
                    'narrative_arc':title,'shots':[{'title':title,'start_sec':0,'end_sec':1}]}
        research = self.root/'research'
        with patch.object(web_research,'_call_keyframe_grid_vlm',side_effect=model),                 patch.object(web_research,'_slice_compact_video_segment',side_effect=AssertionError('unexpected transcode')),                 patch.object(web_research,'extract_run_style_frame',return_value=None),                 patch.object(web_research,'RESEARCH_DIR',research):
            result = web_research.analyze_confirmed_reference('upload:owned',True,prepared=prepared,
                profile='关注动作',focus='抬手时机',max_shots=2,model_call_limit=2,video_recommendation=scope)
        artifact = json.loads((research/(result['research_ref_id']+'.analysis.json')).read_text())
        self.assertEqual(artifact['video_recommendation'],scope)
        facts = project(artifact)
        self.assertNotIn('video_recommendation',facts)
        self.assertEqual(facts['audio_profile'],'mixed')
        self.assertEqual(facts['staging_layout'],'门在画左')
        self.assertEqual(facts['narrative_arc'],'抬手 → 挥手')
        self.assertEqual([s['start_sec'] for s in facts['shots']],[2,22])
        self.assertEqual([(s['start_sec'],s['end_sec'],s['summary']) for s in facts['segment_summaries']],
                         [(2,22,'抬手'),(22,42,'挥手')])

    def pattern(self):
        # Two visually distinct windows in the same second and a long GOP.
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i',
            "color=c=red:s=160x120:r=20:d=2,drawbox=c=blue:t=fill:enable='gte(t,0.5)'",
            '-f','lavfi','-i','sine=frequency=440:sample_rate=16000:d=2','-c:v','libx264',
            '-g','100','-sc_threshold','0','-threads','1','-c:a','aac',str(self.video)],
            capture_output=True,check=True,timeout=15)

    def assert_window(self, prepared, start, channel):
        path = Path(prepared['video_path'])
        meta = web_research._probe_reference_video(path)
        self.assertTrue(meta['has_audio'])
        self.assertAlmostEqual(meta['duration_sec'],.3,delta=.06)
        self.assertAlmostEqual(prepared['analyzed_window'][0],start)
        self.assertAlmostEqual(prepared['analyzed_window'][1],start+.3,delta=.06)
        rgb = subprocess.run(['ffmpeg','-v','error','-i',str(path),'-vf','scale=1:1',
            '-pix_fmt','rgb24','-threads','1','-f','rawvideo','-'],capture_output=True,
            timeout=10,check=True).stdout
        self.assertGreater(len(rgb),0)
        self.assertTrue(all(value > 200 for value in rgb[channel::3]))
        self.assertTrue(all(value < 40 for value in rgb[2-channel::3]))

    def test_external_fractional_windows_are_cropped_and_cached_independently(self):
        self.pattern()
        raw = self.video.read_bytes()
        downloads = self.source_calls
        def fetch(url, headers, timeout, limit):
            downloads.append(url)
            self.assertLessEqual(len(raw),limit)
            return 200,{},raw,url
        for platform in ('douyin','xiaohongshu'):
            item = {'platform':platform,'video_url':'https://fixture.invalid/original','duration_sec':2,
                    'aweme_id':'12345','note_id':'abcdef','note_type':'video'}
            with self.subTest(platform=platform), patch.object(web_research,'load_research_record',return_value=item), \
                    patch.object(web_research,'RESEARCH_CACHE_DIR',self.root/'cache'):
                cards = [web_research.prepare_reference_source('ref_owned',start_sec=a,end_sec=b,http_fetcher=fetch)
                         for a,b in [(.1,.4),(.6,.9),(.1,.4)]]
                self.assertNotEqual(cards[0]['video_path'],cards[1]['video_path'])
                self.assertEqual(cards[0]['video_path'],cards[2]['video_path'])
                self.assert_window(cards[0],.1,0)
                self.assert_window(cards[1],.6,2)
        self.assertEqual(len(downloads),4)

    def test_uploaded_subsecond_windows_do_not_extend_or_overwrite_previous_media(self):
        self.pattern()
        cards = [web_research.prepare_reference_source('upload:owned',start_sec=a,end_sec=b)
                 for a,b in [(.1,.4),(.6,.9)]]
        self.assertNotEqual(cards[0]['video_path'],cards[1]['video_path'])
        self.assert_window(cards[0],.1,0)
        self.assert_window(cards[1],.6,2)

    def test_dash_windows_with_separate_audio_preserve_requested_frames(self):
        self.pattern()
        item = {'platform':'bilibili','duration_sec':2,'cid':789,'bvid':'BV1234567890'}
        audio = self.root/'track.m4a'
        subprocess.run(['ffmpeg','-v','error','-i',str(self.video),'-vn','-c:a','copy',str(audio)],
                       timeout=10,capture_output=True,check=True)
        api = {'code':0,'data':{'dash':{'video':[{'baseUrl':'https://fixture.invalid/video'}],
                                          'audio':[{'baseUrl':'https://fixture.invalid/audio'}]}}}
        def fetch(url, headers, timeout, limit):
            self.source_calls.append(url)
            raw = (json.dumps(api).encode() if 'playurl' in url else
                   (audio if url.endswith('/audio') else self.video).read_bytes())
            return 200,{},raw,url
        with patch.object(web_research,'load_research_record',return_value=item), \
             patch.object(web_research,'RESEARCH_CACHE_DIR',self.root/'cache'):
            cards = [web_research.prepare_reference_source('ref_dash',start_sec=a,end_sec=b,http_fetcher=fetch)
                     for a,b in [(.6,.9),(.65,.95),(.6,.9)]]
            self.assertNotEqual(cards[0]['video_path'],cards[1]['video_path'])
            self.assertEqual(cards[0]['video_path'],cards[2]['video_path'])
            self.assert_window(cards[0],.6,2)
            self.assert_window(cards[1],.65,2)

    def test_unavailable_window_leaves_no_cache_or_gallery_substitution(self):
        item = {'platform':'douyin','duration_sec':8,'aweme_id':'12345','note_type':'video',
                'video_url':'https://fixture.invalid/video','image_urls':['https://fixture.invalid/poster']}
        def fetch(url, headers, timeout, limit):
            self.source_calls.append(url)
            return 200,{},self.video.read_bytes(),url
        cache = self.root/'cache'
        with patch.object(web_research,'load_research_record',return_value=item), \
             patch.object(web_research,'RESEARCH_CACHE_DIR',cache), \
             patch.object(web_research,'_prepare_gallery_contact_sheet',side_effect=AssertionError('gallery fallback')):
            from shared.video_analysis import input_required
            result = web_research.prepare_reference_source('ref_short',start_sec=1,end_sec=4,http_fetcher=fetch)
            self.assertEqual(input_required(result)['a2a_state'],'input-required')
            self.assertNotIn('video_path',result)
        self.assertFalse([p for p in cache.rglob('*') if p.is_file() or p.name.startswith('.')])


if __name__ == '__main__':unittest.main()
