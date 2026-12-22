"""Offline only. Synthetic archived bytes, no search, API, SQL, object service or model."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from live_analysis_workflow import clip
from live_reference_workflow import verify_content, verify_files
from test_v6_workflow_acceptance import reference_business, reference_receipts
from v6_workflow_acceptance import inspect_receipts
from shared.objects import WORKSPACE


def objects(job, count=1):
    record = dict(ref_id=job['ref_id'], kind='video_candidate', platform='bilibili', query='手势控舞 短片',
                  bvid='BV1000000001', page_num=1, cid=0, url='https://www.bilibili.com/video/BV1000000001/')
    base = dict(research_ref_id='analysis_'+job['task_id']+'_r1', platform='bilibili',
                media_ownership='external_reference_only')
    shots = [dict(shot_id=f'shot_{i+1:02d}', title='物体移动', motion_primitive='右移', duration_sec=3,
                  dialogue_suggestion='') for i in range(count)]
    facts = [dict(action='右移', **({'start_sec':i,'end_sec':i+1} if job['video'] else {})) for i in range(count)]
    result = dict(base, a2a_state='completed',status='analyzed_ready',shots_preview=shots)
    artifact = dict(base, schema_version='video_agent.reference_analysis/v1', source_url=record['url'],
                    analysis_task_id=job['task_id'], analysis_job_id=job['id'], analysis_revision=1,
                    observed_shots=facts, shots=[dict(shot) for shot in shots])
    artifact['source_video_path' if job['video'] else 'preview_image_path'] = WORKSPACE+'/'+job['visual_path']
    return record, result, artifact


class ReferenceEvidence(unittest.TestCase):
    def test_no_partial_or_drifted_publication(self):
        for field, key, invalid in [
            ('jobs','outcome','input-required'), ('jobs','confirmed',False), ('jobs','source_ref','other'),
            ('jobs','visual',None), ('jobs','video',None), ('jobs','max_shots',5),
            ('jobs','visual_path','runs/_research/cache/BV1000000002/BV1000000002_p1_c1_preview.mp4'),
            ('analyses','current_job_id','other'), ('analyses','artifact_revision',2), ('analyses','record',None),
            ('analyses','window',[1,8]), ('analysis_steps','action','query'), ('analysis_steps','artifact',None),
            ('dispatches','first_job_id','other'), ('dispatches','confirmation_revision',2),
            ('models','state','expired_unknown'), ('models','kind','responses'), ('models','shots',0),
            ('models','call_key','0'*64), ('jobs','slots',{'1':'f'*64})]:
            with self.subTest(field=field, key=key):
                receipts = reference_receipts()
                receipts[field][0 if field=='models' else -1][key] = invalid
                # No download is authorized even when a synthetic matching digest is supplied.
                self.assertNotEqual(inspect_receipts(receipts,reference_business(receipts),before_read=True),
                                    (set(),set()))
        receipts = reference_receipts()
        business = reference_business(receipts)
        receipts['models'][0]['request_key'] = 'd'*32
        self.assertIn('missing_verified_reference_objects', inspect_receipts(receipts,business)[1])

    def test_missing_search_call_or_missing_file_verification(self):
        receipts = reference_receipts()
        business = reference_business(receipts)
        del business['verified_reference']
        self.assertIn('missing_verified_reference_objects', inspect_receipts(receipts,business)[1])
        receipts['models'].pop()
        self.assertIn('missing_bound_reference_search_models', inspect_receipts(receipts,business)[1])

    def test_search_receipt_alone_or_duplicated_model_is_insufficient(self):
        for duplicate in (True,False):
            receipts = reference_receipts()
            call = receipts['models'][0]
            if duplicate:
                receipts['models'].append(dict(call))
            else:
                call.update(job_id=receipts['jobs'][0]['id'],kind='responses')
            self.assertIn('missing_bound_reference_analysis_models',
                          inspect_receipts(receipts,reference_business(receipts))[1])

    def test_record_shots_and_exact_video_path(self):
        for sprite in (True,False):
            job = reference_receipts(sprite=sprite)['jobs'][1]
            for n in (1,4):
                self.assertEqual(verify_content(job,*objects(job,n)),n)
            for n in (0,5):
                with self.assertRaises(ValueError):
                    verify_content(job,*objects(job,n))
            for index, key, bad in [
                (0,'cid',28),(0,'page_num',2),(0,'query','其他检索'),(0,'bvid','BV1000000002'),
                (1,'a2a_state','input-required'),(1,'shots_preview',[{'shot_id':'shot_01'}]),
                (2,'analysis_job_id','other'),(2,'analysis_revision',2),(2,'source_url','other'),
                (2,'observed_shots',[dict(action='test',start_sec=0,end_sec=10)]),
                (2,'observed_shots',[dict(shot_id='shot_01',start_sec=0,end_sec=4)]),
                (2,'preview_image_path' if sprite else 'source_video_path','unrelated')]:
                with self.subTest(sprite=sprite,key=key), self.assertRaises(ValueError):
                    content = objects(job)
                    content[index][key] = bad
                    verify_content(job,*content)

    def test_read_frozen_bytes_and_stop_on_first_bad_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            flow = SimpleNamespace(deadline=time.monotonic()+30, directory=Path(folder))
            mp4 = clip(flow.directory)
            jpeg = subprocess.run(['ffmpeg','-loglevel','error','-i','pipe:0','-frames:v','1',
                                   '-threads','1','-f','mjpeg','pipe:1'],input=mp4,capture_output=True,
                                  timeout=10,check=True).stdout
            for sprite in (False,True):
                receipts = reference_receipts(sprite=sprite)
                job, task, step = receipts['jobs'][1],receipts['analyses'][0],receipts['analysis_steps'][0]
                record, result, artifact = objects(job)
                files = {}
                def ref(value):
                    body = value if isinstance(value,bytes) else json.dumps(value).encode()
                    digest = hashlib.sha256(body).hexdigest()
                    files[digest] = body
                    return {'size':len(body),'sha256':digest}
                job['visual'] = ref(jpeg if sprite else mp4)
                if not sprite:
                    task['video'] = job['video'] = job['visual']
                job['record'] = task['record'] = ref(record)
                step['result'] = ref(result)
                step['artifact'] = task['artifact'] = ref(artifact)
                def read(store, action, path, *, ref, purpose, deadline):
                    self.assertEqual(action,'get')
                    self.assertEqual(deadline,flow.deadline)
                    path.write_bytes(files[ref['sha256']])
                with patch('shared.objects.ObjectStore'), patch('shared.storyboard_storage.run',side_effect=read) as get:
                    proof = verify_files(flow,receipts)
                    self.assertEqual(get.call_count,4)
                    self.assertEqual(proof['visual'],'keyframes' if sprite else 'video')
                    self.assertEqual(inspect_receipts(receipts,dict(reference_business(receipts),verified_reference=proof)),
                                     (set(),set()))
                    self.assertNotIn('https://',json.dumps(receipts))
                    get.reset_mock()
                    files[job['visual']['sha256']] = b'wrong'
                    with self.assertRaisesRegex(ValueError,'digest'):
                        verify_files(flow,receipts)
                    self.assertEqual(get.call_count,2)
                    get.reset_mock()
                    job['visual'] = ref(b'not a visual input')
                    with self.assertRaisesRegex(ValueError,'decodable'):
                        verify_files(flow,receipts)
                    self.assertEqual(get.call_count,2)
                    get.side_effect = TimeoutError()
                    get.reset_mock()
                    with self.assertRaises(TimeoutError):
                        verify_files(flow,receipts)
                    self.assertEqual(get.call_count,1)
