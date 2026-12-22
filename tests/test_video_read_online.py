"""Async video review must attempt the configured multimodal model by default."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock,patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'experiments'/'video-agent'))
sys.path.insert(0,str(ROOT/'edit-worker'))
import main as edit_main
import video_analysis_job as analysis
from shared.errors import OperationError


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

    def test_boss_video_attachment_is_staged_under_cli_media_root(self):
        asset_id='a'*32
        job={'id':'j'*32,'lease':'l'*32,'conversation_id':'c'*32,'kind':'video_read','run_id':'run',
             'payload':'payload','phase':'queued'}
        job['processing_started_at'] = int(time.time()*1000)
        row={'id':asset_id,'name':'user-video.mp4','media_type':'video/mp4','object_ref':'object'}
        store=Mock()
        transfer = self.enterContext(patch.object(analysis.storyboard_storage, 'run'))
        with tempfile.TemporaryDirectory() as folder,patch.object(edit_main.db,'decode',side_effect=[{'asset_id':asset_id,'mode':'understand'},{'size':1}]), \
             patch.object(edit_main,'stage_workspace'),patch.object(edit_main.media,'inputs',return_value=[row]), \
             patch.object(edit_main.media,'progress'),patch.object(edit_main.media,'phase'), \
             patch.object(edit_main,'run_cli',return_value={'ok':True}) as run:
            root=Path(folder)
            edit_main.process(job,root,store,{})
        transfer.assert_called_once()
        store.get.assert_not_called()
        self.assertEqual(transfer.call_args.kwargs['purpose'], 'video_review')
        self.assertEqual(transfer.call_args.kwargs['ref'], {'size':1})
        self.assertGreater(transfer.call_args.kwargs['deadline'], time.monotonic())
        destination=transfer.call_args.args[2]
        self.assertTrue(destination.is_relative_to(root/'runs'/'_inputs'))
        command=run.call_args.args[0]
        self.assertEqual(command[command.index('--source')+1],str(destination))

    def test_uploaded_reference_video_uses_same_owner_scoped_staging(self):
        job = {'id': 'j'*32, 'lease': 'l'*32, 'conversation_id': 'c'*32, 'kind': 'reference_analyze',
               'run_id': '', 'payload': '{}', 'phase': 'queued'}
        ref = {'size': 1}
        scope = {'source': {'asset_id': 'b'*32, 'name': 'reference.mov', 'object_ref': ref},
                 'operation': {}, 'action': 'create'}
        with tempfile.TemporaryDirectory() as folder, patch.object(analysis.video_analysis, 'model_scope', return_value=scope), \
             patch.object(edit_main.media, 'progress'), patch.object(analysis.storyboard_storage, 'run') as transfer, \
             patch.object(analysis, 'run_cli', side_effect=InterruptedError) as run:
            root = Path(folder)
            store = Mock()
            with self.assertRaisesRegex(OperationError, 'processing_started_at'):
                edit_main.process(job, root, store, {})
            transfer.assert_not_called()
            job['processing_started_at'] = int(time.time()*1000)
            with self.assertRaises(InterruptedError):
                edit_main.process(job, root, store, {})
        transfer.assert_called_once()
        destination = transfer.call_args.args[2]
        self.assertEqual(transfer.call_args.kwargs['ref'], ref)
        self.assertEqual(transfer.call_args.kwargs['purpose'], 'video_analysis_media')
        self.assertTrue(destination.is_relative_to(root/'runs'/'_inputs'))
        command = run.call_args.args[0]
        self.assertIn('--prepare-only', command)
        self.assertEqual(command[command.index('--asset-path')+1], str(destination))
        self.assertGreater(run.call_args.kwargs['timeout'], 0)


if __name__ == '__main__':
    unittest.main()
