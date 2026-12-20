"""Offline original-identity/stream/deadline faults, never cloud or MySQL."""
from contextlib import contextmanager, redirect_stdout, redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import signal
import shutil
import subprocess
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import legacy_paid_budget as journal
import run_real_material_shoot as shoot
import run_real_paid_matrix as matrix
import run_real_upload_reshoot as upload
import run_real_v3_template_shoots as templates
from shared import objects
from shared.errors import Cancelled


class LegacyPaidBoundaries(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.enterContext(patch.object(journal,'DATA',self.root))
        self.enterContext(patch.object(socket,'create_connection',side_effect=AssertionError('offline network')))
        self.enterContext(patch.object(shoot.db,'tx',side_effect=AssertionError('offline SQL')))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.flow=journal.PaidInvocation(self.root/'report.json',100)
        self.case={'cid':'a'*32,'uid':'b'*32,'tid':'c'*32,'lease':'d'*32}

    def test_actual_deadline_cannot_be_swallowed_by_sdk_exception_retry(self):
        old=signal.getsignal(signal.SIGALRM);calls=[]
        with self.assertRaises(journal.InvocationDeadline) as caught:
            with self.flow.deadline(1):
                calls.append('original')
                try:time.sleep(2)
                except Exception:calls.append('retry')
        self.flow.failure(caught.exception)
        saved=json.loads(self.flow.output.read_text())
        self.assertEqual(calls,['original'])
        self.assertTrue(saved['deadline']['expired'])
        self.assertTrue(saved['credit_budget']['blocked'])
        self.assertEqual(signal.getsignal(signal.SIGALRM),old)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0],0)
        with self.assertRaises(RuntimeError):self.flow.available()

    def test_deadline_journal_failure_stops_before_fixture_and_restores_prior_timer(self):
        calls=[]
        with patch.object(self.flow,'save',side_effect=OSError('controlled journal')):
            with self.assertRaises(OSError):
                with self.flow.deadline(1):calls.append('fixture')
        self.assertEqual(calls,[])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0],0)
        signal.setitimer(signal.ITIMER_REAL,5)
        try:
            with self.flow.deadline(10):
                self.assertLessEqual(signal.getitimer(signal.ITIMER_REAL)[0],5)
                time.sleep(.01)
            self.assertLess(signal.getitimer(signal.ITIMER_REAL)[0],5)
            self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0],4)
        finally:signal.setitimer(signal.ITIMER_REAL,0)

    def owned_case(self):
        with patch.object(shoot,'create_case',side_effect=lambda items,original_identity:dict(original_identity)):
            return self.flow.create_case([{'id':1,'current_version':1}])

    def test_expiry_inside_original_submission_retains_intent_and_skips_cleanup(self):
        case=self.owned_case();attempt=None;calls=[]
        with patch.object(shoot,'cleanup',side_effect=AssertionError('no unknown cleanup')) as cleanup:
            try:
                with self.flow.deadline(1):
                    try:
                        attempt=self.flow.begin_sandbox(case,{'protocol_version':2,'title':'fixture','instruction':'fixture',
                            'harness':'deepseek','input_mode':'none','input_refs':[],'result_mode':'text','expected_artifacts':[]})
                        calls.append('original_submit')
                        time.sleep(2)  # Controlled original request with no receipt.
                        calls.append('next_submit')
                    finally:self.flow.cleanup(case)
            except journal.InvocationDeadline as error:self.flow.failure(error)
            else:self.fail('Deadline must interrupt the original call')
            cleanup.assert_not_called()
        saved=json.loads(self.flow.output.read_text())
        self.assertEqual(calls,['original_submit'])
        self.assertEqual(saved['attempts'][0]['state'],'submit_intent')
        self.assertEqual(saved['attempts'][0]['cid'],case['cid'])
        self.assertTrue(saved['credit_budget']['blocked'])
        self.assertFalse(saved['fixtures'][0]['cleanup_complete'])

    def test_expiry_inside_cleanup_blocks_any_second_cleanup_or_fixture(self):
        case=self.owned_case();calls=[]
        def slow_cleanup(original):
            self.assertEqual(original,case);calls.append('original_cleanup');time.sleep(2)
        with patch.object(shoot,'cleanup',side_effect=slow_cleanup) as cleanup:
            try:
                with self.flow.deadline(1):self.flow.cleanup(case)
            except journal.InvocationDeadline as error:self.flow.failure(error)
            else:self.fail('Deadline must interrupt cleanup')
            with self.assertRaises(RuntimeError):self.flow.cleanup(case)
            cleanup.assert_called_once()
        self.assertEqual(calls,['original_cleanup'])
        self.assertTrue(json.loads(self.flow.output.read_text())['credit_budget']['blocked'])
        with self.assertRaises(RuntimeError):self.flow.create_case([])

    def test_cumulative_multi_fixture_time_budget_and_validation(self):
        self.assertEqual(matrix.invocation_seconds('paid_v3_trouble_sequential',2400),10800)
        self.assertEqual(matrix.invocation_seconds('paid_generation_change_mind',2400),7200)
        for value in ('0','86401','-1','1.2','True','999999999'):
            with self.assertRaises(Exception):journal.total_timeout(value)
        self.assertEqual(journal.total_timeout('86400'),86400)

    def test_invalid_total_timeout_precedes_fixture_or_journal_in_all_entries(self):
        for entry in (shoot,upload,templates,matrix):
            for value in ('0','86401','-1'):
                with patch.object(sys,'argv',['entry','--max-credits','10','--total-timeout',value]), \
                        patch.object(journal,'PaidInvocation') as constructor,redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:entry.main()
                    self.assertEqual(error.exception.code,2);constructor.assert_not_called()

    def ref(self,body):return {'storage':'s3','size':len(body),'sha256':hashlib.sha256(body).hexdigest()}

    def test_stream_original_bytes_sha_and_exact_reservation_before_get(self):
        body=b'original bytes';ref=self.ref(body);closed=[]
        def blocks(*args):
            saved=json.loads(self.flow.output.read_text())
            self.assertEqual(saved['downloads']['reserved_bytes'],len(body))
            try:yield body[:4];yield body[4:]
            finally:closed.append(True)
        with patch.object(objects,'ObjectStore') as store:
            store.return_value.iter_bytes.side_effect=blocks
            evidence=journal.download_video(ref,self.root/'result',budget=self.flow)
            store.return_value.iter_bytes.assert_called_once_with(ref,0,len(body)-1)
        self.assertEqual((self.root/'result').read_bytes(),body)
        self.assertEqual(evidence,{'bytes':len(body),'sha256':ref['sha256']})
        self.assertEqual(closed,[True])

    def test_invalid_size_hash_overflow_and_journal_failure_never_get(self):
        body=b'ok';ref=self.ref(body)
        invalid=[{**ref,'size':0},{**ref,'size':True},{**ref,'size':journal.MAX_VIDEO_BYTES+1},{**ref,'sha256':'bad'}]
        with patch.object(objects,'ObjectStore') as store:
            for item in invalid:
                with self.assertRaises(ValueError):journal.download_video(item,self.root/'none',budget=self.flow)
            self.flow.report['downloads']={'count':32,'reserved_bytes':0}
            with self.assertRaises(ValueError):journal.download_video(ref,self.root/'none',budget=self.flow)
            self.flow.report['downloads']={'count':0,'reserved_bytes':journal.MAX_DOWNLOAD_BYTES}
            with self.assertRaises(ValueError):journal.download_video(ref,self.root/'none',budget=self.flow)
            self.flow.report.pop('downloads')
            with patch.object(self.flow,'save',side_effect=OSError('full disk')):
                with self.assertRaises(OSError):journal.download_video(ref,self.root/'none',budget=self.flow)
            store.assert_not_called()

    def test_short_changed_or_oversized_stream_rejected_and_closed_without_retry(self):
        for index,body in enumerate((b'a',b'zz',b'abc')):
            closed=[]
            def blocks(*args):
                try:yield body
                finally:closed.append(True)
            with patch.object(objects,'ObjectStore') as store:
                store.return_value.iter_bytes.side_effect=blocks
                with self.assertRaises(ValueError):journal.download_video(self.ref(b'ab'),self.root/str(index),budget=self.flow)
                self.assertEqual(store.return_value.iter_bytes.call_count,1)
            self.assertEqual(closed,[True])
            self.assertLessEqual((self.root/str(index)).stat().st_size,2)
        self.assertEqual(self.flow.report['downloads']['reserved_bytes'],6)

    def test_assets_and_allocations_reject_sentinel_before_remote_work(self):
        cur=Mock();cur.fetchall.return_value=[{'object_ref':{},'media_type':'video/mp4'}]*33
        with self.assertRaisesRegex(RuntimeError,'count'):shoot.original_video_assets(cur,self.case,'e'*32)
        sql,args=cur.execute.call_args.args
        self.assertIn('LIMIT 33',sql);self.assertNotIn('media_type LIKE',sql)
        self.assertEqual(args,(self.case['cid'],'eeeeeeee-%'))
        cur.fetchall.return_value=[{'object_ref':None,'media_type':'video/mp4'}]
        with self.assertRaisesRegex(RuntimeError,'16 KiB'):shoot.original_video_assets(cur,self.case,'e'*32)
        cur.fetchall.return_value=[{'state':'retired'}]*65
        with self.assertRaisesRegex(RuntimeError,'allocation'):matrix.allocation_rows(cur,'e'*32)
        sql,args=cur.execute.call_args.args
        self.assertIn('LIMIT 65',sql);self.assertNotIn('is_deleted',sql)
        self.assertEqual(args,('e'*32,))

    def test_wait_job_result_bound_blocks_decode_and_preserves_original_polling(self):
        cur=Mock()
        @contextmanager
        def tx():yield cur
        for size in (262145,-1,True):
            cur.fetchone.return_value={'status':'completed','phase':'done','result_bytes':size,'result':None}
            with patch.object(shoot.db,'tx',tx),patch.object(shoot.db,'decode',side_effect=AssertionError('no oversized decode')):
                with self.assertRaisesRegex(RuntimeError,'256 KiB'):shoot.wait_job('e'*32,2)
            sql,args=cur.execute.call_args.args
            self.assertIn('OCTET_LENGTH(result)<=262144',sql);self.assertIn('LIMIT 1',sql)
            self.assertEqual(args,('e'*32,))
        cur.fetchone.side_effect=[{'status':'running','phase':'generate','result_bytes':0,'result':None},
                                 {'status':'completed','phase':'done','result_bytes':2,'result':'{}'}]
        with patch.object(shoot.db,'tx',tx),patch.object(shoot.time,'sleep') as sleep:
            result=shoot.wait_job('e'*32,2)
            self.assertEqual(result['result'],{});sleep.assert_called_once_with(3)
        cur.fetchone.side_effect=None;cur.fetchone.return_value=None
        with patch.object(shoot.db,'tx',tx):
            with self.assertRaisesRegex(RuntimeError,'missing or archived'):shoot.wait_job('e'*32,2)

    def test_actual_ffprobe_keeps_original_content_package_and_orientation_assertions(self):
        ffmpeg=shutil.which('ffmpeg')
        if not ffmpeg or not shutil.which('ffprobe'):self.skipTest('Local FFmpeg required')
        source=self.root/'source.mp4'
        subprocess.run([ffmpeg,'-hide_banner','-loglevel','error','-f','lavfi','-i','color=red:s=32x16:r=12:d=1',
                        '-an','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True,timeout=15,capture_output=True)
        body=source.read_bytes();ref=self.ref(body)
        rows=[{'id':'9'*32,'name':'eeeeeeee-0-shot_v1.mp4','media_type':'video/mp4','object_ref':json.dumps(ref)}]
        refs=[{'item_id':1,'item_version':2,'is_deleted':0},{'item_id':2,'item_version':3,'is_deleted':0}]
        packages=[{'id':1,'kind':'blueprint','entity_id':'original_blueprint'},
                  {'id':2,'kind':'character','entity_id':'original_character'}]
        cur=Mock()
        @contextmanager
        def tx():yield cur
        (self.root/'tmp').mkdir()
        self.flow.report['attempts'].append(dict(job_id='e'*32,cid=self.case['cid'],shot_ids=['shot']))
        settled = [dict(job_id='e'*32,conversation_id=self.case['cid'],item_id='shot',state='completed',
                        task_id='task',request_key='original')]
        job = dict(status='completed',result=dict(provider_attempts=settled,video_results=[
            dict(shot_id='shot',task_id='task',status='completed',local_path='shot_v1.mp4',tech_ok=True,version=1)]))
        with patch.object(shoot.db,'tx',tx),patch.object(shoot,'DATA',self.root),patch.object(objects,'ObjectStore') as store:
            store.return_value.iter_bytes.side_effect=lambda *args: (chunk for chunk in (body,))
            cur.fetchall.side_effect=[rows,refs,packages,settled]
            result=shoot.verify(self.case,'e'*32,job,
                                expected_entities=('original_blueprint','original_character'),minimum_packages=2,portrait=False,budget=self.flow)
            self.assertEqual(result['content'],{'bytes':len(body),'sha256':ref['sha256']})
            self.assertEqual(result['video_packets'],12)
            self.assertEqual((result['width'],result['height']),(32,16))
            cur.fetchall.side_effect=[rows,refs,packages,settled]
            with self.assertRaisesRegex(RuntimeError,'portrait'):
                shoot.verify(self.case,'e'*32,job,portrait=True,budget=self.flow)
            cur.fetchall.side_effect=[rows,refs*33]
            before=store.return_value.iter_bytes.call_count
            with self.assertRaisesRegex(RuntimeError,'package count'):
                shoot.verify(self.case,'e'*32,job,budget=self.flow)
            self.assertEqual(store.return_value.iter_bytes.call_count,before)
            for bad_items in (packages[:1],packages+[packages[0]]):
                cur.fetchall.side_effect=[rows,refs,bad_items]
                with self.assertRaisesRegex(RuntimeError,'package identity'):
                    shoot.verify(self.case,'e'*32,job,budget=self.flow)
                self.assertEqual(store.return_value.iter_bytes.call_count,before)

    def test_sandbox_update_parent_fence_and_cancel_block_before_followup_insert(self):
        for error in (shoot.db.LeaseLost(),Cancelled()):
            cur=Mock()
            with patch.object(matrix,'seed_parent',side_effect=error),patch.object(matrix.sandbox_agents,'update') as update:
                with self.assertRaises(type(error)):matrix.update_original_sandbox(cur,self.case,'f'*32,'e'*32)
                cur.execute.assert_not_called();update.assert_not_called()
        cur=Mock();cur.fetchone.return_value=None
        with patch.object(matrix,'seed_parent'),patch.object(matrix.sandbox_agents,'update') as update:
            with self.assertRaises(Cancelled):matrix.update_original_sandbox(cur,self.case,'f'*32,'e'*32)
            update.assert_not_called();self.assertEqual(cur.execute.call_count,1)

    def test_followup_rollback_on_closed_job_or_changed_turn_real_sql_null_semantics(self):
        # SQLite exercises the same predicates/transaction rollback, not MySQL locks.
        for old_cancel,reply,rowcount,expected in ((None,'accepted',1,True),('2026-12-16','accepted',1,False),
                                                 (None,'closed',1,False),(None,'accepted',0,False)):
            with sqlite3.connect(':memory:') as conn:
                conn.execute('CREATE TABLE turns(id TEXT PRIMARY KEY,conversation_id TEXT,owner_id TEXT,status TEXT,cancel_requested TEXT,is_deleted INTEGER)')
                conn.execute('INSERT INTO turns VALUES(?,?,?,?,?,0)',(self.case['tid'],self.case['cid'],self.case['uid'],'completed',old_cancel));conn.commit()
                cursor=conn.cursor()
                class Cursor:
                    rowcount=1
                    def execute(inner,sql,args):
                        if sql.startswith('INSERT'):
                            cursor.execute('INSERT INTO turns VALUES(?,?,?,?,NULL,0)',(args[0],args[1],args[2],'running'))
                        else:
                            cursor.execute(sql.replace(' FORCE INDEX (uk_turn_id)','').replace(' FOR UPDATE','').replace('%s','?'),args)
                        inner.rowcount=cursor.rowcount if not sql.startswith('UPDATE') else rowcount
                    def fetchone(inner):return cursor.fetchone()
                observed=[]
                def update(cur,cid,turn,jid,*args,**kwargs):
                    observed.append((cid,turn,jid));return {'status':reply,'revision':1}
                with patch.object(matrix,'seed_parent'),patch.object(matrix.sandbox_agents,'update',side_effect=update):
                    try:
                        with conn:result=matrix.update_original_sandbox(Cursor(),self.case,'f'*32,'e'*32)
                    except (Cancelled,RuntimeError):
                        self.assertFalse(expected)
                    else:self.assertTrue(expected);self.assertEqual(result['revision'],1)
                self.assertEqual(conn.execute('SELECT status FROM turns WHERE id=?',('f'*32,)).fetchone(),('completed',) if expected else None)
                if old_cancel is not None:self.assertEqual(observed,[])
