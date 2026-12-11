"""Async video review must attempt the configured multimodal model by default."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'experiments'/'video-agent'))
sys.path.insert(0,str(ROOT/'edit-worker'))
import main as edit_main


class VideoReadOnline(unittest.TestCase):
    def test_worker_does_not_force_offline_video_review(self):
        job={'id':'j'*32,'lease':'l'*32,'conversation_id':'c'*32,'kind':'video_read','run_id':'run','payload':'payload'}
        with tempfile.TemporaryDirectory() as folder,patch.object(edit_main.db,'decode',return_value={'source':'shot_03','mode':'qc_audit'}), \
             patch.object(edit_main,'stage_workspace'),patch.object(edit_main.media,'inputs',return_value=[]), \
             patch.object(edit_main.media,'progress'),patch.object(edit_main.media,'phase'), \
             patch.object(edit_main,'run_cli',return_value={'ok':True}) as run:
            result=edit_main.process(job,Path(folder),Mock(),{})
        command=run.call_args.args[0]
        self.assertEqual(result,{'ok':True})
        self.assertIn('video-read',command)
        self.assertNotIn('--offline-only',command)


if __name__=='__main__':unittest.main()
