"""Real FFmpeg verifies explicit source identity; no external providers."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import orchestrator
from scripts.real_machine_hooks import DirectToolEvidence
from core.media_ops import extract_run_style_frame


class SelectedTakeFrame(unittest.TestCase):
    def test_selected_take_and_original_never_silently_substitute(self):
        with tempfile.TemporaryDirectory() as folder,patch.object(orchestrator,'RUNS_ROOT',Path(folder)):
            state=orchestrator.init_run_plan(blueprint_id='free_create',max_shots=1)
            rid=state['run_id'];shot=state['video_shots'][0];sid=shot['shot_id']
            root=orchestrator.run_dir_of(rid)
            files={name:root/(name+'.mp4') for name in ('original','v1','v2')}
            for name,target in files.items():
                source='testsrc2=size=96x64:rate=10:duration=1' if name=='v1' else 'color=c=black:s=96x64:d=1'
                subprocess.run(['ffmpeg','-y','-f','lavfi','-i',source,'-an','-c:v','libx264',
                                '-preset','ultrafast','-pix_fmt','yuv420p',str(target)],
                               check=True,capture_output=True,timeout=20)
            shot.update(source_clip_local=str(files['original']),generated_local_path=str(files['v2']),
                        active_take_index=1,takes=[{'local_path':str(files['v1'])},{'local_path':str(files['v2'])}])
            orchestrator.save_run_state(state)
            orchestrator.patch_run_stage(rid,'select_take',{'shot_id':sid,'take_index':0})
            trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'run_id':rid}))
            frames, sources = [], []
            def extract(source, *, missing=False):
                def invoke():
                    sources.append(source)
                    if missing:
                        with self.assertRaises(FileNotFoundError):
                            extract_run_style_frame(rid, source)
                        return None
                    frame = extract_run_style_frame(rid, source)
                    self.assertEqual(frame['source'], source)
                    self.assertTrue(Path(frame['local_path']).is_file())
                    frames.append(frame)
                    return frame
                return trace.call('extract_run_style_frame', invoke,
                    lambda row: dict(result_category='frame' if row else 'source_missing', result_count=int(bool(row))))
            selected=extract('generated:'+sid)
            original=extract('original:'+sid)
            self.assertEqual(selected['source_video_path'],str(files['v1']))
            self.assertEqual(original['source_video_path'],str(files['original']))
            self.assertNotEqual(Path(selected['local_path']).read_bytes(),Path(original['local_path']).read_bytes())
            self.assertEqual(extract(sid)['source_video_path'],str(files['original']))
            files['v1'].unlink()
            extract('generated:'+sid, missing=True)
            state=orchestrator.load_run_state(rid);shot=state['video_shots'][0]
            shot.pop('takes');shot.pop('active_take_index');shot['generated_local_path']=str(files['v2'])
            orchestrator.save_run_state(state)
            self.assertEqual(extract('generated:'+sid)['source_video_path'],str(files['v2']))
            files['original'].unlink()
            extract('original:'+sid, missing=True)

            def route():
                self.assertEqual([c['name'] for c in trace.calls], ['extract_run_style_frame'] * 6)
                self.assertEqual(sources, ['generated:'+sid, 'original:'+sid, sid, 'generated:'+sid,
                                           'generated:'+sid, 'original:'+sid])
                return dict(matched_count=len(sources))
            def identity():
                self.assertEqual([row['source_video_path'] for row in frames],
                                 [str(files[key]) for key in ('v1','original','original','v2')])
                return dict(matched_count=len(frames))
            def unique():
                saved = orchestrator.load_run_state(rid)['style_frames']
                self.assertEqual([r['frame_id'] for r in saved], [r['frame_id'] for r in frames])
                self.assertEqual(len(set(r['frame_id'] for r in saved)), 4)
                self.assertEqual(len(list((root/'style_frames').glob('*.png'))), 4)
                return dict(resource_count=len(saved))
            trace.assertion('dedicated_tools_first',route)
            trace.assertion('original_identity_preserved',identity)
            trace.assertion('no_duplicate_side_effects',unique)


if __name__=='__main__':unittest.main()
