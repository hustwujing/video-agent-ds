"""Actual SQL selection, media admission and original identity recovery."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic
import re
import os
import tempfile
from pathlib import Path
import unittest
from todos_decision_evidence import decisions
from unittest.mock import patch

import check_v4_interactions as fixtures
from shared import db, director_context, interactions, media, reference_dispatch, research_selection, turns, workspace_projection
from shared.objects import digest
from v6_research_hooks import OwnedRedis


class ReferenceDispatch(OwnedRedis,unittest.TestCase):
    def setUp(self):
        fixtures.Interactions.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,XIAOBAI_REDIS_PREFIX='dispatch-test:'+db.ident()+':',
                          XIAOBAI_QUEUE_OWNER_LIMIT='8')
    cleanup = fixtures.Interactions.cleanup
    job = fixtures.Interactions.job
    actor = fixtures.Interactions.actor
    decide = fixtures.Interactions.decide

    def fixture(self, refs=('ref_bv_first','ref_bv_second'), *, select=True, url_mode=False,
                create_card=True, direct_analyze=False):
        actor=self.actor()
        job=media.claim('discovery')
        payload={**db.decode(job['payload']), 'direct_analyze':direct_analyze}
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='reference_discover',payload=%s WHERE id=%s",(db.encode(payload),job['id']))
        result={'mode':'search','requires_user_confirmation':True,
                'video_candidates':[{'ref_id':ref} for ref in refs]}
        if url_mode:
            self.assertEqual(len(refs),1)
            result={'mode':'url','status':'metadata_only','ref_id':refs[0]}
        media.finish({**job,'kind':'reference_discover'},result=result)
        root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='reference-dispatch-')))
        manifest={}
        for ref in refs:
            path=root/(ref+'.json')
            path.write_text(db.encode({'ref_id':ref,'url':'https://example.com/owned-reference'}))
            manifest['runs/_research/'+ref+'.json']=digest(path)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),actor[0]))
            workspace_projection.replace(cur,actor[0],manifest)
            cur.execute('SELECT group_id FROM research_selection_groups WHERE discovery_job_id=%s',(job['id'],))
            group=cur.fetchone()['group_id']
            if not create_card:
                self.assertFalse(select)
                return actor,None,group
            options=[{'id':str(i),'label':ref,'ref_token':'research_ref:'+ref} for i,ref in enumerate(refs)]
            card=interactions.create(cur,actor[0],actor[2],actor[3],{
                'gate_type':'reference_select','media_modality':'video','selection_mode':'multi',
                'title':'选择参考','research_group_id':group,'options':options},workspace=db.fingerprint(manifest),
                resolved={item['id']:{'media':[{'kind':'video','url':'./owned.mp4'}]} for item in options})
        if select:self.decide(actor,card,selected_ids=['0'])
        return actor,card,group

    def snapshot(self, actor):
        return director_context.snapshot(actor[0],actor[3],deadline=monotonic()+10)

    def submit(self, actor, ref='ref_bv_first'):
        return media.submit(actor[0],actor[3],actor[2],'reference_analyze',None,
                            {'ref_id':ref,'user_confirmed':True})

    def state(self, actor, ref='ref_bv_first'):
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('SELECT state,first_job_id,confirmation_gate_id FROM reference_analysis_dispatches '
                        'WHERE conversation_id=%s AND ref_id=%s',(actor[0],ref))
            return cur.fetchone()

    @decisions(1,1,1,submits=3,jobs=1)
    def test_actual_click_restores_across_noninteraction_turn_and_accepts_only_selected_ref(self):
        actor,card,_=self.fixture()
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[{'ref_id':'ref_bv_first'}])
        # The original director input predates discovery and has no click receipt.
        with self.assertRaisesRegex(ValueError,'明确确认'):
            self.submit(actor,'ref_bv_second')
        accepted=self.submit(actor)
        self.assertEqual(self.submit(actor),accepted)
        self.assertEqual(self.state(actor),{'state':'attempted','first_job_id':accepted['job_id'],
                                         'confirmation_gate_id':card['id']})
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur,actor[0],accepted['job_id']),'cancelled')
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])

    @decisions(1,1,1,submits=2,jobs=1)
    def test_url_card_confirmation_survives_across_turns_without_promoting_a_tool_boolean(self):
        ref='ref_url_owned_direct'
        actor,card,_=self.fixture((ref,),select=False,url_mode=True)
        self.assertIsNone(self.state(actor,ref))
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with self.assertRaisesRegex(ValueError,'明确确认'):
            self.submit(actor,ref)
        self.decide(actor,card,selected_ids=['0'])
        # Re-read in independent transactions, with the original non-card turn:
        # neither a cached click nor the interaction continuation grants this use.
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[{'ref_id':ref}])
        with db.tx() as cur:
            cur.execute('SELECT direct_confirmed FROM reference_candidates WHERE conversation_id=%s AND ref_id=%s',
                        (actor[0],ref))
            self.assertFalse(cur.fetchone()['direct_confirmed'])
        accepted=self.submit(actor,ref)
        self.assertEqual(self.state(actor,ref)['confirmation_gate_id'],card['id'])
        self.assertEqual(self.state(actor,ref)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with db.tx() as cur:media.cancel(cur,actor[0],accepted['job_id'])
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])

    @decisions(0,0,0,submits=2,jobs=1)
    def test_supplied_url_needs_no_search_decision_but_original_direct_continuation_is_required(self):
        ref='ref_owned_direct_continuation'
        actor,_,group=self.fixture((ref,),select=False,url_mode=True,create_card=False,direct_analyze=True)
        self.assertFalse(self.snapshot(actor)['groups'])
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with db.tx() as cur:
            research_selection.require_plan(cur,actor[0],'plan_init',{})
            with self.assertRaisesRegex(ValueError,'尚未由用户确认'):
                research_selection.require_plan(cur,actor[0],'plan_init',{'research_ref_id':ref})
        with self.assertRaisesRegex(ValueError,'明确确认'):self.submit(actor,ref)
        # End the fixture's original input, then claim the real persisted media
        # continuation with a fresh lease instead of manufacturing a new source.
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s',(actor[0],))
        conversation,turn=turns.claim()
        self.assertEqual((turn['source'],turn['origin_turn_id']),('media',actor[2]))
        resumed=(actor[0],actor[1],turn['id'],conversation['lease'])
        accepted=self.submit(resumed,ref)
        self.assertEqual(self.state(resumed,ref)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.state(resumed,ref)['state'],'attempted')
        with db.tx() as cur:
            research_selection.require_plan(cur,actor[0],'plan_init',{'research_ref_id':ref})
            cur.execute('SELECT state,confirmation_gate_id FROM research_selection_groups WHERE group_id=%s',(group,))
            self.assertEqual(cur.fetchone(),{'state':'selected','confirmation_gate_id':None})

    @decisions(0,0,0,submits=1)
    def test_url_without_original_direct_authority_does_not_inherit_a_media_continuation(self):
        ref='ref_owned_unconfirmed_url'
        actor,_,_=self.fixture((ref,),select=False,url_mode=True,create_card=False)
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s',(actor[0],))
        conversation,turn=turns.claim()
        resumed=(actor[0],actor[1],turn['id'],conversation['lease'])
        with self.assertRaisesRegex(ValueError,'明确确认'):self.submit(resumed,ref)
        self.assertIsNone(self.state(resumed,ref))
        self.assertEqual(self.snapshot(resumed)['pending_analysis'],[])

    @decisions(1,2,1,submits=2,jobs=1)
    def test_click_and_media_admission_roll_back_their_projection(self):
        actor,card,_=self.fixture(select=False)
        with self.assertRaisesRegex(RuntimeError,'injected'):
            with db.tx() as cur:
                interactions.respond(cur,actor[0],actor[1],card['id'],{
                    'request_id':db.ident(),'revision':1,'action':'select','selected_ids':['0']})
                raise RuntimeError('injected')
        self.assertIsNone(self.state(actor))
        self.decide(actor,card,selected_ids=['0'])
        with patch.object(db,'event',side_effect=RuntimeError('injected')):
            with self.assertRaisesRegex(RuntimeError,'injected'):self.submit(actor)
        self.assertEqual(self.state(actor)['state'],'pending')
        self.assertIsNone(self.state(actor)['first_job_id'])
        self.assertEqual(self.submit(actor)['status'],'queued')

    @decisions(1,2,1,submits=2,jobs=1)
    def test_duplicate_concurrent_admission_keeps_one_original_and_two_selected_remain_usable(self):
        actor,card,_=self.fixture(select=False)
        request=db.ident()
        receipt=self.decide(actor,card,request,selected_ids=['0','1'])
        self.assertEqual(receipt,self.decide(actor,card,request,selected_ids=['0','1']))
        barrier=Barrier(2)
        def call():
            barrier.wait(timeout=10)
            return self.submit(actor)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(call) for _ in range(2)]
            first,second=[future.result(timeout=20) for future in futures]
        self.assertEqual(first,second)
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[{'ref_id':'ref_bv_second'}])
        with db.tx() as cur:
            cur.execute('SELECT ref_token,selected,usable FROM research_selection_candidates '
                        'WHERE conversation_id=%s ORDER BY ref_token LIMIT 3',(actor[0],))
            self.assertTrue(all(row['selected'] and row['usable'] for row in cur.fetchall()))

    @decisions(1,1,1,submits=1,jobs=1)
    def test_reselection_never_resurrects_completed_or_unknown_or_cancelled_attempt(self):
        actor,card,group=self.fixture()
        accepted=self.submit(actor)
        for terminal in ('completed','failed','cancelled'):
            with self.subTest(terminal=terminal),db.tx() as cur:
                # Exact projection transitions do not depend on the media terminal.
                cur.execute('UPDATE media_jobs SET status=%s WHERE id=%s',(terminal,accepted['job_id']))
                reference_dispatch.withdraw(cur,actor[0],group)
                reference_dispatch.selected(cur,actor[0],group,card['id'],1,['ref_bv_first'])
                self.assertFalse(reference_dispatch.allows(cur,actor[0],'ref_bv_first'))
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])

    @decisions(1,1,1,submits=2,jobs=2)
    def test_actual_unknown_finish_and_rediscovery_do_not_restore_pending(self):
        actor,_,_=self.fixture()
        accepted=self.submit(actor)
        job=media.claim('editing',admission=True)
        self.assertEqual(job['id'],accepted['job_id'])
        self.assertEqual(media.finish(job,result={'error':{'code':'owned_unknown','side_effect_state':'unknown'}},failed=True),'failed')
        self.assertEqual(self.state(actor)['state'],'attempted')
        discovered=media.submit(actor[0],actor[3],actor[2],'reference_discover',None,{'query':'再次检索'})
        discovery=media.claim('discovery')
        self.assertEqual(discovery['id'],discovered['job_id'])
        media.finish(discovery,result={'mode':'search','requires_user_confirmation':True,
                                      'video_candidates':[{'ref_id':'ref_bv_first'}]})
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with db.tx() as cur:
            reference_dispatch.accepted(cur,actor[0],'ref_bv_first',db.ident())
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])

    @decisions(1,3,1,submits=2)
    def test_withdrawal_run_focus_owner_and_expiry_boundaries(self):
        actor,card,group=self.fixture(select=False)
        with self.assertRaises(ValueError):self.decide((actor[0],db.ident(),*actor[2:]),card,selected_ids=['0'])
        with self.assertRaises(ValueError):self.decide(actor,{**card,'revision':2},selected_ids=['0'])
        self.assertIsNone(self.state(actor))
        self.decide(actor,card,selected_ids=['0'])
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET active_run='owned-plan' WHERE id=%s",(actor[0],))
        self.assertEqual(self.snapshot(actor)['pending_analysis'],[])
        with db.tx() as cur:
            reference_dispatch.withdraw(cur,actor[0],group)
        with self.assertRaisesRegex(ValueError,'明确确认'):self.submit(actor)
        self.assertEqual(self.state(actor)['state'],'withdrawn')
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(actor[0],))
        with self.assertRaises(db.LeaseLost):self.submit(actor)

    @decisions(1,1,1)
    def test_pending_read_skips_history_and_returns_bounded_page(self):
        actor,card,group=self.fixture()
        with db.tx() as cur:
            cur.executemany('INSERT INTO reference_analysis_dispatches(conversation_id,ref_id,state,first_job_id) '
                "VALUES(%s,%s,'attempted',%s)",[(actor[0],'old_'+str(i),db.ident()) for i in range(2048)])
            for i in range(6):reference_dispatch.selected(cur,actor[0],db.ident(),card['id'],1,['next_'+str(i)])
        self.assertEqual(len(self.snapshot(actor)['pending_analysis']),3)
        sql=("SELECT ref_id FROM reference_analysis_dispatches FORCE INDEX(idx_reference_dispatch_pending) "
             "WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 3")
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('EXPLAIN '+sql,(actor[0],))
            self.assertEqual(cur.fetchone()['key'],'idx_reference_dispatch_pending')
            cur.execute('EXPLAIN ANALYZE '+sql,(actor[0],))
            plan=next(iter(cur.fetchone().values()))
            reads=re.findall(r'actual time=[^\n)]*?rows=([\d.e+-]+) loops=(\d+)',plan)
            self.assertTrue(reads,plan)
            self.assertTrue(all(float(rows)*int(loops)<=3 for rows,loops in reads),plan)

    @decisions(1,1,1,submits=1,jobs=1,conversions=3)
    def test_offline_backfill_preserves_cancelled_attempt_exact_clicks_and_all_original_columns(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance
        actor,card,_=self.fixture(select=False)
        self.decide(actor,card,selected_ids=['0','1'])
        accepted=self.submit(actor)
        with db.tx() as cur:
            media.cancel(cur,actor[0],accepted['job_id'])
            cur.execute('DELETE FROM reference_analysis_dispatches')
        with self.assertRaisesRegex(RuntimeError,'Offline'):conversion.run()
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            before.pop('database_maintenance',None)
            before.pop('reference_analysis_dispatches',None)
            conversion.run()
            first=maintenance.data_fingerprints()['reference_analysis_dispatches']
            conversion.run()
            self.assertEqual(first,maintenance.data_fingerprints()['reference_analysis_dispatches'])
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},
                                              order_by={name:row['order'] for name,row in before.items()})
            self.assertEqual(before,after)
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.state(actor,'ref_bv_second')['state'],'pending')

    @decisions(5,2,2,conversions=2)
    def test_offline_url_conversion_preserves_decisions_requests_and_exact_original_times(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance
        expected={}
        for name,mode,action in [('url',True,None),('selected',True,'select'),('skipped',True,'decline'),
                                 ('search',False,None),('deleted',True,None)]:
            actor,card,group=self.fixture(('ref_owned_'+name,),select=False,url_mode=mode)
            if action:self.decide(actor,card,action=action,selected_ids=['0'] if action=='select' else [])
            with db.tx() as cur:
                if mode and not action:
                    cur.execute("UPDATE research_selection_groups SET state='pending' WHERE group_id=%s",(group,))
                if name=='deleted':
                    cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s',(actor[0],))
            expected[group]={'url':'available','selected':'selected','skipped':'skipped',
                             'search':'pending','deleted':'pending'}[name]
        with maintenance.offline(test_database=True),patch.object(conversion,'PAGE',2):
            before=maintenance.data_fingerprints()
            before.pop('database_maintenance',None)
            before.pop('reference_analysis_dispatches',None)
            columns={name:[col for col in row['columns'] if name!='research_selection_groups' or col!='state']
                     for name,row in before.items()}
            order={name:row['order'] for name,row in before.items()}
            before=maintenance.data_fingerprints(columns=columns,order_by=order)
            self.assertEqual(conversion.run()['available_url_groups'],1)
            first=maintenance.data_fingerprints()['research_selection_groups']
            self.assertEqual(conversion.run()['available_url_groups'],0)
            self.assertEqual(first,maintenance.data_fingerprints()['research_selection_groups'])
            self.assertEqual(before,maintenance.data_fingerprints(columns=columns,order_by=order))
        with db.tx() as cur:
            cur.execute('SELECT group_id,state FROM research_selection_groups ORDER BY id LIMIT 6')
            self.assertEqual({row['group_id']:row['state'] for row in cur.fetchall()},expected)

    @decisions(1,0,0,groups=2)
    def test_offline_url_conversion_ignores_no_candidate_and_rejects_mismatched_provenance(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance
        actor,_,group=self.fixture(('ref_owned_url_guard',),select=False,url_mode=True)
        with db.tx() as cur:
            cur.execute("UPDATE research_selection_groups SET state='pending' WHERE group_id=%s",(group,))
            cur.execute("UPDATE media_jobs SET result=JSON_REMOVE(result,'$.ref_id') WHERE conversation_id=%s AND kind='reference_discover'",(actor[0],))
        with maintenance.offline(test_database=True):
            self.assertEqual(conversion._url_groups(),0)
            with db.tx() as cur:
                cur.execute("UPDATE media_jobs SET result=JSON_SET(result,'$.ref_id','ref_other_url') "
                            "WHERE conversation_id=%s AND kind='reference_discover'",(actor[0],))
            with self.assertRaisesRegex(RuntimeError,'candidate differs'):conversion._url_groups()
            with db.tx() as cur:
                cur.execute('SELECT state FROM research_selection_groups WHERE group_id=%s',(group,))
                self.assertEqual(cur.fetchone()['state'],'pending')

    @decisions(1,1,1,conversions=2)
    def test_missing_original_receipt_or_deleted_parent_never_backfills_authority(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance
        actor,_,_=self.fixture()
        with db.tx() as cur:
            cur.execute('DELETE FROM reference_analysis_dispatches')
            cur.execute('UPDATE interaction_receipts SET is_deleted=1 WHERE conversation_id=%s',(actor[0],))
        with maintenance.offline(test_database=True):conversion.run()
        self.assertIsNone(self.state(actor))
        with db.tx() as cur:
            cur.execute('UPDATE interaction_receipts SET is_deleted=0 WHERE conversation_id=%s',(actor[0],))
            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s',(actor[0],))
        with maintenance.offline(test_database=True):conversion.run()
        self.assertIsNone(self.state(actor))

    @decisions(1,1,1,submits=1,jobs=1,conversions=2)
    def test_migration_interruption_stays_unready_and_resume_cannot_create_second_attempt(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance, v4_schema
        actor,_,_=self.fixture()
        accepted=self.submit(actor)
        with db.tx() as cur:cur.execute('DELETE FROM reference_analysis_dispatches')
        with maintenance.offline(test_database=True):
            conversion.mark('building')
            with patch.object(conversion,'_selections',side_effect=RuntimeError('interrupted')):
                with self.assertRaisesRegex(RuntimeError,'interrupted'):conversion.run()
            with self.assertRaisesRegex(RuntimeError,'migration is incomplete'):v4_schema.require_ready()
            conversion.run()
            conversion.mark('ready')
            v4_schema.require_ready()
        self.assertEqual(self.state(actor)['first_job_id'],accepted['job_id'])
        self.assertEqual(self.state(actor)['state'],'attempted')

    @decisions(1,1,1,conversions=1)
    def test_malformed_exact_click_fails_closed_before_ready(self):
        from scripts import convert_reference_dispatch as conversion
        from shared import maintenance
        actor,card,_=self.fixture()
        with db.tx() as cur:
            cur.execute('DELETE FROM reference_analysis_dispatches')
            cur.execute("UPDATE interaction_gates SET content=JSON_SET(content,'$.options[0].id','wrong') WHERE gate_id=%s",(card['id'],))
        with maintenance.offline(test_database=True):
            conversion.mark('building')
            with self.assertRaisesRegex(RuntimeError,'identities mismatch'):conversion.run()
            with db.tx() as cur:
                cur.execute('SELECT state FROM runtime_protocol_state WHERE protocol=%s',(conversion.PROTOCOL,))
                self.assertEqual(cur.fetchone()['state'],'building')


if __name__ == '__main__':
    unittest.main()
