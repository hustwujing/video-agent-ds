"""Offline fixture lifecycle contract only: no SQL, cloud or background worker."""
from contextlib import ExitStack, contextmanager, redirect_stdout
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
import run_real_v3_director_extensions as entry
import director_seed_journal
import owned_case_cleanup as owned


class DirectorCleanupHandoff(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.object(entry,'DATA',Path(self.temp.name)))
        self.enterContext(patch.object(director_seed_journal,'DATA',Path(self.temp.name)))
        self.enterContext(patch.object(socket,'create_connection',side_effect=AssertionError('offline test attempted network')))
        self.enterContext(patch.object(entry.db,'tx',side_effect=AssertionError('offline test attempted SQL')))
        self.output=io.StringIO();self.enterContext(redirect_stdout(self.output))
        self.case={'uid':'a'*32,'cid':'b'*32,'tid':'c'*32,'lease':'d'*32,'username':'real-material-'+'a'*12}
        self.case['_handoff']=entry.SeedHandoff(self.case)

    def test_director_idle_waits_for_sandbox_cleanup_in_the_existing_poll(self):
        cur = Mock()
        job = dict(pk_id=1, status='completed', kind='agent_edit')
        groups = []
        for phase in ['cleanup', 'cleanup', 'done', 'done']:
            groups.extend(([{**job, 'phase': phase}], [{'status': 'completed'}]))
        cur.fetchall.side_effect = groups
        @contextmanager
        def transaction():
            yield cur
        with patch.object(entry.db, 'tx', transaction), patch.object(entry.time, 'sleep') as sleep:
            _, jobs = entry.wait_conversation({'cid': self.case['cid'], '_seed': Mock(remaining=lambda: 10)})
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(jobs[0]['phase'], 'done')
        self.assertEqual(cur.execute.call_count, 8)
        self.assertIn('phase', cur.execute.call_args_list[0].args[0])

    def test_known_cleanup_reason_survives_the_seed_journal(self):
        journal = Mock(blocked=False, remaining=lambda: 30)
        with patch.object(entry, '_cleanup_seed_case', side_effect=owned.CleanupIncomplete('media_unfinished')):
            with self.assertRaisesRegex(owned.CleanupIncomplete, 'media_unfinished'):
                entry.cleanup_seed_case(dict(self.case, _seed=journal))
        journal.cleaned.assert_called_once_with(False)

    def test_exact_reference_fixture_uses_a_distinct_selected_take(self):
        from shared.objects import digest
        from shared.workspace import video_names
        root = Path(self.temp.name)
        source = root / 'source.mp4'
        source.write_bytes(b'bounded original bytes')
        shot = dict(shot_id='shot_03', source_clip_local=str(source), shot_state='generate', status='pending')
        state = dict(run_id='original', video_shots=[shot])
        name = entry.seed_review_take(root, state, shot)
        self.assertEqual(name, 'runs/original/generated/shot_03_v1.mp4')
        self.assertEqual((root / name).read_bytes(), source.read_bytes())
        manifest = {name: digest(source)}
        self.assertEqual(video_names(root, manifest, state, 'shot_03'), {name})
        with self.assertRaises(RuntimeError):
            entry.seed_review_take(root, state, shot)
        manifest[name]['sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            video_names(root, manifest, state, 'shot_03')

    def test_direct_audit_requires_original_receipts_and_handoff(self):
        journal=director_seed_journal.SeedJournal()
        case=dict(journal.original,_seed=journal)
        job=dict(turn_id=case['tid'],id='e'*32,kind='video_read',status='completed')
        journal.received(journal.begin('create_fixture',{}),journal.original)
        journal.received(journal.begin('prepare_workspace',{}),dict(run_id='original'))
        with patch.object(entry.media,'submit',return_value=dict(job_id=job['id'])):
            entry.submit_seed_video(case,'original')
        with self.assertRaises(RuntimeError):
            entry.verify_audit_origin(case,job)
        with patch.object(entry,'finish_seed'):
            entry.recorded_handoff(case)
        entry.verify_audit_origin(case,job)
        for change in (dict(id='f'*32),dict(turn_id='f'*32),dict(status='failed'),dict(kind='agent_edit')):
            with self.assertRaises(RuntimeError):
                entry.verify_audit_origin(case,dict(job,**change))
        ops=journal.state['operations']
        for obj,change in ((ops[2]['arguments'],dict(cid='other')),(ops[2]['arguments'],dict(lease='other')),
                (ops[2]['arguments'],dict(run_id='other')),(ops[2],dict(operation='enqueue_user')),
                (ops[2],dict(state='unknown')),(ops[3]['receipt'],dict(seed_released=False)),
                (journal.state,dict(operations=ops+[ops[2]]))):
            with patch.dict(obj,change),self.assertRaises(RuntimeError):
                entry.verify_audit_origin(case,job)
        entry.db.tx.assert_not_called()

    def intent(self):
        self.case['_handoff'].save('handoff-intent',{k:self.case[k] for k in ('uid','cid','tid')})

    def cleanup_boundaries(self,state='ready'):
        self.enterContext(patch.object(entry,'handoff_cleanup_state',return_value=state))
        self.enterContext(patch.object(owned,'owned',return_value=True))
        self.wait=self.enterContext(patch.object(owned,'wait_done',return_value=True))
        self.archive=self.enterContext(patch.object(owned,'archive_account',return_value=True))
        self.delete=self.enterContext(patch('api.studio.delete_conversation',return_value={'status':'deleting'}))
        self.old=self.enterContext(patch.object(entry,'cleanup',side_effect=AssertionError('cannot use old seed lease')))

    def test_identity_is_private_immutable_and_mismatch_stops_before_sql(self):
        journal=self.case['_handoff'];identity=journal.load('identity')
        self.assertEqual(identity,{k:self.case[k] for k in ('uid','cid','tid','lease','username')})
        self.assertEqual(journal.path.stat().st_mode&0o777,0o700)
        self.assertEqual((journal.path/'identity.json').stat().st_mode&0o777,0o600)
        with self.assertRaises(FileExistsError):journal.save('identity',identity)
        self.case['cid']='e'*32
        with self.assertRaisesRegex(ValueError,'identity changed'):entry.finish_seed(self.case)
        self.assertEqual(journal.load('identity'),identity)
        entry.db.tx.assert_not_called()
        self.assertNotIn('d'*32,self.output.getvalue())

    def test_failed_durable_intent_does_not_release_seed(self):
        with patch.object(entry.SeedHandoff,'_sync',side_effect=OSError('controlled fsync failure')):
            with self.assertRaises(OSError):entry.finish_seed(self.case)
        entry.db.tx.assert_not_called()
        self.assertFalse((self.case['_handoff'].path/'handoff-complete.json').exists())

    def test_exact_owner_lease_turn_cas_and_commit_receipt(self):
        class Cursor:
            rowcount=1
            def __init__(self):self.calls=[]
            def execute(self,sql,args):self.calls.append((sql,args))
        cur=Cursor();events=[]
        @contextmanager
        def transaction():
            self.assertEqual(self.case['_handoff'].load('handoff-intent')['tid'],self.case['tid'])
            events.append('begin');yield cur;events.append('committed')
        def released(cursor,kind,tid):
            self.assertIs(cursor,cur);self.assertEqual((kind,tid),('turn',self.case['tid']));events.append('material_release')
        with patch.object(entry.db,'tx',transaction),patch.object(entry.materials,'release',side_effect=released):
            entry.finish_seed(self.case)
        self.assertEqual(cur.calls[0][1],tuple(self.case[k] for k in ('cid','uid','lease','tid')))
        self.assertIn('lease_until>NOW(6)',cur.calls[0][0])
        self.assertEqual(cur.calls[1][1],tuple(self.case[k] for k in ('tid','cid','uid')))
        self.assertIn("status='running'",cur.calls[1][0])
        self.assertEqual(events,['begin','material_release','committed'])
        self.assertTrue(self.case['_handoff'].load('handoff-complete')['seed_released'])
        with self.assertRaises(FileExistsError):entry.finish_seed(self.case)
        self.assertEqual(len(cur.calls),2)

    def test_lost_seed_lease_or_commit_retains_intent_without_releasing_again(self):
        for mode in ('lease_changed','commit_unknown'):
            with self.subTest(mode=mode):
                self.case['_handoff']=entry.SeedHandoff(self.case)
                cur=Mock();cur.rowcount=0 if mode=='lease_changed' else 1
                @contextmanager
                def transaction():
                    yield cur
                    if mode=='commit_unknown':raise ConnectionError('controlled commit receipt loss')
                with patch.object(entry.db,'tx',transaction),patch.object(entry.materials,'release') as release:
                    with self.assertRaises((RuntimeError,ConnectionError)):entry.finish_seed(self.case)
                self.assertEqual(release.call_count,0 if mode=='lease_changed' else 1)
                self.assertFalse((self.case['_handoff'].path/'handoff-complete.json').exists())
                self.assertTrue((self.case['_handoff'].path/'handoff-intent.json').exists())

    def test_terminal_delete_wait_and_repeat_never_reuses_seed_lease(self):
        self.intent();self.cleanup_boundaries()
        self.assertTrue(entry.cleanup_seed_case(self.case))
        self.delete.assert_called_once_with(self.case['cid'],self.case['uid'])
        self.wait.assert_called_once();self.archive.assert_called_once()
        self.assertEqual(self.case['_handoff'].load('delete-receipt'),{'http_status':200})
        # A second cleanup observes the original deletion; no second DELETE.
        entry.handoff_cleanup_state.return_value='already_deleting'
        self.assertTrue(entry.cleanup_seed_case(self.case))
        self.assertEqual(self.delete.call_count,1)
        self.assertEqual(self.archive.call_count,2)
        self.old.assert_not_called()

    def test_active_unknown_and_changed_owner_keep_exact_fixture(self):
        self.intent();self.cleanup_boundaries()
        for reason in ('fixture_identity','seed_handoff_unconfirmed','director_unfinished','model_unresolved',
                       'media_unfinished','sandbox_unresolved','sandbox_model_unresolved',
                       'director_model_unresolved','fixture_job_bound','fixture_model_bound'):
            entry.handoff_cleanup_state.return_value=reason
            with self.subTest(reason=reason),self.assertRaisesRegex(owned.CleanupIncomplete,reason):
                entry.cleanup_seed_case(self.case)
        self.delete.assert_not_called();self.archive.assert_not_called();self.wait.assert_not_called()
        self.assertFalse((self.case['_handoff'].path/'delete-intent.json').exists())

    def test_delete_race_rejection_and_unknown_are_not_replayed(self):
        self.intent();self.cleanup_boundaries()
        for error in (HTTPException(409,'controlled active race'),ConnectionError('controlled lost receipt')):
            self.case['_handoff']=entry.SeedHandoff(self.case);self.intent()
            self.delete.side_effect=error
            with self.assertRaises(owned.CleanupIncomplete):entry.cleanup_seed_case(self.case)
            before=self.delete.call_count
            with self.assertRaisesRegex(owned.CleanupIncomplete,'original_delete_unconfirmed'):
                entry.cleanup_seed_case(self.case)
            self.assertEqual(self.delete.call_count,before)
        self.wait.assert_not_called();self.archive.assert_not_called()

    def test_lost_delete_receipt_can_observe_original_deletion_without_resubmit(self):
        self.intent();self.cleanup_boundaries();self.delete.side_effect=ConnectionError('controlled lost receipt')
        with self.assertRaises(owned.CleanupIncomplete):entry.cleanup_seed_case(self.case)
        entry.handoff_cleanup_state.return_value='already_deleting'
        self.assertTrue(entry.cleanup_seed_case(self.case))
        self.assertEqual(self.delete.call_count,1);self.archive.assert_called_once()

    def test_original_failure_is_not_masked_by_cleanup_or_journal_error(self):
        self.intent();self.cleanup_boundaries();self.delete.side_effect=ConnectionError('controlled cleanup failure')
        original=TimeoutError('original controlled observer timeout')
        with self.assertRaises(TimeoutError) as caught:
            try:raise original
            finally:self.assertFalse(entry.cleanup_seed_case(self.case))
        self.assertIs(caught.exception,original)
        self.assertIn('cleanup_unknown',self.output.getvalue())
        self.assertNotIn('controlled cleanup failure',self.output.getvalue())

    def test_before_handoff_uses_unchanged_artificial_lease_cleanup(self):
        def original_cleanup(case):
            self.assertIsNone(sys.exc_info()[0])
            return True
        with patch.object(entry,'cleanup',side_effect=original_cleanup) as old,patch.object(entry,'handoff_cleanup_state') as guard:
            self.assertTrue(entry.cleanup_seed_case(self.case))
        old.assert_called_once_with(self.case);guard.assert_not_called()

    def test_journal_failure_retains_exact_created_case_and_original_error(self):
        journal=entry.SeedJournal();case={**journal.original,'_seed':journal}
        case['_handoff']=entry.SeedHandoff(case)
        failure=OSError('controlled journal disk failure')
        save=journal.save
        def fail_receipt():
            if journal.state['operations'] and journal.state['operations'][-1]['state']=='received':raise failure
            return save()
        with patch.object(entry,'preallocate_seed_case',return_value=case),\
             patch.object(entry,'select_items',return_value=[]),patch.object(entry,'create_case',return_value=journal.original) as created,\
             patch.object(journal,'save',side_effect=fail_receipt),patch.object(entry,'emit') as emit:
            with self.assertRaises(OSError) as caught:entry.director_extract_qc_continuation()
        self.assertIs(caught.exception,failure);emit.assert_not_called();entry.db.tx.assert_not_called()
        created.assert_called_once_with([],original_identity=journal.original)
        records=[json.loads(line) for line in self.output.getvalue().splitlines()]
        retained=next(row for row in records if row['event']=='real_case.cleanup')
        self.assertEqual(retained['reason'],'original_seed_operation_unconfirmed')
        self.assertFalse(retained['cleanup_complete'])
        self.assertEqual((retained['owner_id'],retained['conversation_id'],retained['seed_turn_id']),
                         tuple(case[k] for k in ('uid','cid','tid')))

    def test_three_success_receipts_follow_cleanup_and_are_absent_on_cleanup_failure(self):
        for name,kind in [('director_extract_qc_continuation','extract_qc'),
                          ('exact_reference_video_audit','video_read'),
                          ('director_agent_custom_work_continuation','agent_edit')]:
            for failure in (False,True):
                with self.subTest(name=name,failure=failure),ExitStack() as stack:
                    cur=Mock();cur.fetchone.side_effect=[{'seq':1},{'seq':2},{'checkpoint':{'original':True}},{'n':1}]
                    cur.fetchall.return_value=[]
                    @contextmanager
                    def transaction():yield cur
                    stack.enter_context(patch.object(entry.db,'tx',transaction))
                    stack.enter_context(patch.object(entry.db,'enqueue',return_value='original-turn'))
                    stack.enter_context(patch.object(entry,'preallocate_seed_case',return_value=self.case))
                    stack.enter_context(patch.object(entry,'create_seed_case',return_value=self.case))
                    stack.enter_context(patch.object(entry,'prepare_huaqiang_case',return_value=(self.case,'original-run')))
                    stack.enter_context(patch.object(entry,'recorded_handoff'))
                    stack.enter_context(patch.object(entry,'enqueue_seed_user',return_value='e'*32))
                    stack.enter_context(patch.object(entry,'callback_receipt',return_value=({'seq':2},{'original':True},1)))
                    stack.enter_context(patch.object(entry,'wait_conversation',return_value=([],[{'kind':kind,'status':'completed'}])))
                    stack.enter_context(patch.object(entry,'submit_seed_video',return_value={'job_id':'f'*32}))
                    stack.enter_context(patch.object(entry,'wait_seed_job',return_value={'status':'completed','result':{'engine':'actual:decision_rubric'}}))
                    stack.enter_context(patch.object(entry,'review_stages',return_value=[]))
                    order=[]
                    def clean(case):
                        self.assertIs(case,self.case);order.append('cleanup')
                        if failure:raise owned.CleanupIncomplete('controlled retained fixture')
                        return True
                    stack.enter_context(patch.object(entry,'cleanup_seed_case',side_effect=clean))
                    emit=stack.enter_context(patch.object(entry,'emit',side_effect=lambda *a,**k:order.append('emit')))
                    if failure:
                        with self.assertRaises(owned.CleanupIncomplete):getattr(entry,name)()
                        emit.assert_not_called();self.assertEqual(order,['cleanup'])
                    else:
                        getattr(entry,name)();self.assertEqual(order,['cleanup','emit'])
                        self.assertEqual(emit.call_args.args,(name,))
                        self.assertEqual(emit.call_args.kwargs['conversation_id'],self.case['cid'])

    def test_read_guard_binds_original_rows_and_bounds_history(self):
        parent={'owner_id':self.case['uid'],'is_deleted':0,'lease':None,'director_turn_id':None}
        seed={'conversation_id':self.case['cid'],'owner_id':self.case['uid'],'status':'completed'}
        job={'id':'f'*32,'status':'completed','phase':'done'}
        for variant,expected in [('normal','ready'),('owner','fixture_identity'),('seed','seed_handoff_unconfirmed'),
                                 ('lease','director_unfinished'),('discovery','model_unresolved'),('media','media_unfinished'),
                                 ('job_bound','fixture_job_bound'),('allocation','sandbox_unresolved'),
                                 ('gateway','sandbox_model_unresolved'),('director','director_model_unresolved'),
                                 ('model_bound','fixture_model_bound')]:
            with self.subTest(variant=variant):
                cur=Mock();cur.fetchone.side_effect=[
                    {**parent,**({'owner_id':'e'*32} if variant=='owner' else {'lease':'new'} if variant=='lease' else {})},
                    {**seed,**({'status':'running'} if variant=='seed' else {})},
                    {'id':1} if variant=='allocation' else None,
                    {'id':2} if variant=='gateway' else None]
                jobs=[{**job,'status':'running'}] if variant=='media' else [job]*5 if variant=='job_bound' else [job]
                models=[{'state':'unknown'}] if variant=='director' else [{'state':'completed'}]*65 if variant=='model_bound' else []
                cur.fetchall.side_effect=[jobs,models]
                @contextmanager
                def transaction():yield cur
                with patch.object(entry.db,'tx',transaction),patch('shared.discovery_models.unresolved_for_conversation',return_value=variant=='discovery'):
                    self.assertEqual(entry.handoff_cleanup_state(self.case),expected)
                for call in cur.execute.call_args_list:
                    sql,args=call.args;self.assertTrue(sql.startswith('SELECT '));self.assertIn('LIMIT ',sql)
                    self.assertTrue(args[0] in (self.case['cid'],self.case['tid'],('f'*32,)))


    def test_gateway_original_ids_are_bounded_to_four_before_query(self):
        parent={'owner_id':self.case['uid'],'is_deleted':0,'lease':None,'director_turn_id':None}
        seed={'conversation_id':self.case['cid'],'owner_id':self.case['uid'],'status':'completed'}
        # Deliberately unsorted, sparse IDs: only the original tuple is authorized.
        identities=('f'*32,'1'*32,'a'*32,'3'*32,'e'*32)
        for count in (0,1,4,5):
            with self.subTest(count=count):
                ids=identities[:count]
                cur=Mock();cur.fetchone.side_effect=[parent,seed,None,None]
                cur.fetchall.side_effect=[[{'id':jid,'status':'completed','phase':'done'} for jid in ids],[]]
                @contextmanager
                def transaction():yield cur
                with patch.object(entry.db,'tx',transaction),patch('shared.discovery_models.unresolved_for_conversation',return_value=False):
                    self.assertEqual(entry.handoff_cleanup_state(self.case),'fixture_job_bound' if count==5 else 'ready')
                calls=cur.execute.call_args_list
                media_calls=[c for c in calls if 'FROM media_jobs ' in c.args[0]]
                self.assertEqual(len(media_calls),1)
                self.assertEqual(media_calls[0].args[1],(self.case['cid'],))
                self.assertIn('LIMIT 5',media_calls[0].args[0])
                for table,states in [('sandbox_allocation_attempts',"('active','retiring')"),
                                     ('model_gateway_requests',"('started','unknown')")]:
                    selected=[c for c in calls if 'FROM '+table+' ' in c.args[0]]
                    self.assertEqual(len(selected),1 if count in (1,4) else 0)
                    if selected:
                        sql,args=selected[0].args
                        self.assertEqual(args,(ids,))
                        self.assertIn('job_id IN %s',sql)
                        self.assertIn('state IN '+states,sql)
                        self.assertTrue(sql.endswith('LIMIT 1'))
                self.assertEqual(len(calls),3 if count==5 else 4 if count==0 else 6)


if __name__=='__main__':unittest.main()
