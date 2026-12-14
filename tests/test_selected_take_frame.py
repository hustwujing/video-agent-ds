"""Real FFmpeg verifies explicit source identity; no external providers."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from core import orchestrator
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
            selected=extract_run_style_frame(rid,'generated:'+sid)
            original=extract_run_style_frame(rid,'original:'+sid)
            self.assertEqual(selected['source_video_path'],str(files['v1']))
            self.assertEqual(original['source_video_path'],str(files['original']))
            self.assertNotEqual(Path(selected['local_path']).read_bytes(),Path(original['local_path']).read_bytes())
            self.assertEqual(extract_run_style_frame(rid,sid)['source_video_path'],str(files['original']))
            files['v1'].unlink()
            with self.assertRaises(FileNotFoundError):extract_run_style_frame(rid,'generated:'+sid)
            state=orchestrator.load_run_state(rid);shot=state['video_shots'][0]
            shot.pop('takes');shot.pop('active_take_index');shot['generated_local_path']=str(files['v2'])
            orchestrator.save_run_state(state)
            self.assertEqual(extract_run_style_frame(rid,'generated:'+sid)['source_video_path'],str(files['v2']))
            files['original'].unlink()
            with self.assertRaises(FileNotFoundError):extract_run_style_frame(rid,'original:'+sid)


if __name__=='__main__':unittest.main()
