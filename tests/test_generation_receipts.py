"""Receipt identity, late siblings and deduplication with isolated direct assets."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch
from shared import db
from shared.credit_ledger import LedgerError
from shared.generation_receipts import reconcile_receipts, reuse_completion
from shared.workspace import generation_inputs
from test_direct_takes import fixture, state, update


class ReceiptTests(unittest.TestCase):
    def test_duplicate_take_keeps_original_input_including_explicit_missing_history(self):
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID':'original-job'}):
            take={'task_id':'original-task','media_job_id':'original-job','prompt':None,'model':None,
                  'input_history_status':'unavailable','version':1}
            item={'takes':[take]}
            result={'task_id':'original-task','prompt':'later edit','model':'later-model',
                    'submitted_prompt':'later wire','generation_input_ref':{'size':10},'version':2}
            self.assertTrue(reuse_completion(item,result))
            self.assertIsNone(result['prompt']);self.assertIsNone(result['model'])
            self.assertNotIn('submitted_prompt',result);self.assertNotIn('generation_input_ref',result)
            self.assertEqual(result['version'],1);self.assertEqual(item['takes'],[take])

    def test_legacy_duplicate_estimate_preserves_active_and_archives_history(self):
        state={'resolution':'720p','credits_spent':13000,'video_shots':[
            {'shot_id':'shot_01','duration_sec':5,'takes':[{'task_id':'a'}]},
            {'shot_id':'shot_02','duration_sec':6,'takes':[{'task_id':'b'}]},
            {'shot_id':'shot_03','duration_sec':6,'active_take_index':26,'takes':[{'task_id':'c','local_path':f'v{i}.mp4','version':i} for i in range(1,28)]}],
            'design_image_stage':[{'design_id':'ref','takes':[{'task_id':'image'}]}]}
        result=reconcile_receipts(state,{})
        self.assertEqual(result['duplicate_receipts'],26);self.assertEqual(state['credits_spent'],1300)
        self.assertEqual(state['video_shots'][2]['takes'][0]['local_path'],'v27.mp4')
        self.assertEqual(len(state['receipt_replays']),26)
        inputs=generation_inputs(state)
        self.assertNotIn('receipt_replays',inputs);self.assertNotIn('takes',inputs['video_shots'][2]);self.assertEqual(len(state['receipt_replays']),26)
        self.assertEqual(reconcile_receipts(state,{})['duplicate_receipts'],0)
        state['video_shots'].append({'shot_id':'unknown','duration_sec':1,'takes':[{},{}]})
        self.assertEqual(reconcile_receipts(state,{})['duplicate_receipts'],0)

    def test_recovery_flag_alone_cannot_bypass_authorization(self):
        data = state()
        job, _ = fixture(data)
        args = db.decode(job['payload'])
        with patch.dict(os.environ, XIAOBAI_MEDIA_RECOVERY_ONLY='1'):
            direct_dispatch._batch(job, args)
            for change in (dict(owner_id='x'*32), dict(conversation_id='c'*32), dict(run_id='other')):
                with self.assertRaises(LedgerError):
                    direct_dispatch._batch(dict(job, **change), args)
            with self.assertRaises(LedgerError):
                direct_dispatch._batch(job, dict(args, approval_id='f'*32))

    def test_committed_job_replays_original_fields_without_resubmitting(self):
        data = state()
        job, assets = fixture(data)
        current, manifest = update(data, job, assets)
        saved = deepcopy(current)
        with patch('shared.direct_media.DirectMediaAdapter.submit', side_effect=AssertionError), \
                patch('shared.db.tx', side_effect=AssertionError):
            replay = update(current, job, assets, manifest)
            self.assertEqual(replay, (saved, manifest))
            current['design_image_stage'][0]['takes'][0]['prompt'] = 'edited'
            with self.assertRaises(ValueError):
                update(current, job, assets, manifest)

    def test_pending_sibling_then_replay_does_not_recommit_original(self):
        data = state()
        data['video_shots'].append(dict(data['video_shots'][0], shot_id='t'))
        job, assets = fixture(data, 'ark-video')
        current, manifest = update(data, job, {'s':assets['s']})
        first = deepcopy(current['video_shots'][0])
        self.assertEqual(current['video_shots'][1]['status'], 'pending')
        for _ in range(2):
            current, manifest = update(current, job, assets, manifest)
            self.assertEqual([len(s['takes']) for s in current['video_shots']], [1,1])
            self.assertEqual(current['video_shots'][0], first)
            self.assertEqual(len(manifest), 2)
        current['video_shots'][0]['status'] = 'pending_repair'
        repair, rows = fixture(current, 'ark-video', jid='6'*32)
        final, _ = update(current, repair, rows, manifest)
        self.assertEqual([len(s['takes']) for s in final['video_shots']], [2,1])
        self.assertEqual(final['video_shots'][0]['takes'][0], first['takes'][0])

    def test_batch_identity_mismatch_stops_before_new_work(self):
        data = state()
        data['design_image_stage'].append(dict(data['design_image_stage'][0], design_id='e'))
        job, _ = fixture(data)
        args = db.decode(job['payload'])
        for ids in (['e'], ['d', 'd'], ['e', 'd'], ['d', 'e', 'extra']):
            with self.assertRaises(LedgerError):
                direct_dispatch._batch(job, dict(args, shot_ids=ids))


if __name__ == '__main__':
    unittest.main()
