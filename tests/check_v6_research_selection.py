"""Real isolated SQL/queue/card selection fences; no model or remote provider."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import unittest
import os

import check_v4_interactions as fixtures
from shared import db, interactions, media, turns, research_selection as research
from v6_research_hooks import OwnedRedis, research_evidence


class ResearchSelection(OwnedRedis,unittest.TestCase):
    def setUp(self):
        fixtures.Interactions.setUp(self)
        os.environ.update(XIAOBAI_QUEUE_OWNER_LIMIT='8',XIAOBAI_REDIS_URL=self.redis_url,
                          XIAOBAI_REDIS_PREFIX='research-test:'+db.ident()+':')
    cleanup=fixtures.Interactions.cleanup
    job=fixtures.Interactions.job
    actor=fixtures.Interactions.actor
    decide=fixtures.Interactions.decide

    def complete(self, actor, tokens, *, cancel=False):
        job=media.claim('discovery')
        self.assertEqual(job['conversation_id'],actor[0])
        if cancel:
            with db.tx() as cur:self.assertEqual(media.cancel(cur,actor[0],job['id']),'cancelling')
        media.finish(job,result={'images':[{'ref_token':token} for token in tokens]})
        with db.tx() as cur:
            cur.execute('SELECT result,status FROM media_jobs WHERE id=%s',(job['id'],))
            row=cur.fetchone()
        return job,db.decode(row['result']),row['status']

    def card(self, actor, tokens, **extra):
        options=[{'id':str(index),'label':'同名角色','ref_token':token} for index,token in enumerate(tokens)]
        with db.tx() as cur:
            return interactions.create(cur,actor[0],actor[2],actor[3],{'gate_type':'reference_select','title':'同名候选',
                'media_modality':'image','options':options,**extra},workspace=db.fingerprint({}),
                resolved={item['id']:{'media':[{'kind':'image','url':'./owned-test.png'}]} for item in options})

    def require(self, actor, name='plan_init', args=None):
        with db.tx() as cur:research.require_plan(cur,actor[0],name,args or {})

    @research_evidence({'media.finish': 1, 'interactions.create': 1, 'interactions.respond': 2, 'research.require_plan': 3})
    def test_actual_finish_blocks_until_exact_selection_and_preserves_unselected_guard(self):
        actor=self.actor();tokens=['research_img:111111111111','research_img:222222222222']
        job,result,status=self.complete(actor,tokens)
        self.assertEqual(status,'completed');group=result['research_groups'][0]['group_id']
        with self.assertRaisesRegex(ValueError,'明确跳过'):self.require(actor)
        card=self.card(actor,tokens,research_group_id=group)
        request=db.ident();receipt=self.decide(actor,card,request,selected_ids=['0'])
        self.assertEqual(receipt,self.decide(actor,card,request,selected_ids=['0']))
        self.require(actor,args={'slots':{'hero':{'research_img':tokens[0]}}})
        with self.assertRaisesRegex(ValueError,'尚未由用户确认'):self.require(actor,args={'slots':[tokens[1]]})
        with db.tx() as cur:
            cur.execute('SELECT discovery_job_id,confirmation_gate_id,confirmation_revision,state FROM research_selection_groups WHERE group_id=%s',(group,))
            row=cur.fetchone()
            self.assertEqual((row['discovery_job_id'],row['confirmation_gate_id'],row['confirmation_revision'],row['state']),
                             (job['id'],card['id'],1,'selected'))

    @research_evidence({'media.cancel': 1, 'media.finish': 2, 'research.require_plan': 1})
    def test_cancelled_late_completion_never_creates_pending_group(self):
        actor=self.actor();job,result,status=self.complete(actor,['research_img:111111111111'],cancel=True)
        self.assertEqual(status,'cancelled');self.assertNotIn('research_groups',result)
        self.require(actor)
        with db.tx() as cur:
            cur.execute('SELECT id FROM research_selection_groups WHERE conversation_id=%s LIMIT 1',(actor[0],))
            self.assertIsNone(cur.fetchone())
        with self.assertRaises(db.LeaseLost):media.finish(job,result={'images':[{'ref_token':'research_img:111111111111'}]})

    @research_evidence({'media.finish': 1, 'interactions.create': 1, 'interactions.respond': 1, 'research.require_plan': 2})
    def test_explicit_skip_releases_pending_without_authorizing_candidate(self):
        actor=self.actor();token='research_img:111111111111';self.complete(actor,[token]);card=self.card(actor,[token])
        self.decide(actor,card,action='decline',selected_ids=[])
        self.require(actor)
        with self.assertRaisesRegex(ValueError,'尚未由用户确认'):self.require(actor,args={'source_refs':[token]})

    @research_evidence({'media.finish': 1, 'interactions.create': 1, 'interactions.respond': 4, 'research.require_plan': 2})
    def test_click_rollback_owner_and_revision_preserve_pending(self):
        actor=self.actor();token='research_img:111111111111';self.complete(actor,[token]);card=self.card(actor,[token])
        with self.assertRaisesRegex(ValueError,'对话不存在'):self.decide((actor[0],db.ident(),*actor[2:]),card,selected_ids=['0'])
        with self.assertRaisesRegex(ValueError,'版本'):self.decide(actor,{**card,'revision':2},selected_ids=['0'])
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                interactions.respond(cur,actor[0],actor[1],card['id'],{'request_id':db.ident(),'revision':1,'action':'select','selected_ids':['0']})
                raise RuntimeError('rollback')
        with self.assertRaisesRegex(ValueError,'明确跳过'):self.require(actor)
        self.decide(actor,card,selected_ids=['0']);self.require(actor)

    @research_evidence({'media.finish': 1, 'interactions.create': 3, 'interactions.respond': 2, 'research.require_plan': 2})
    def test_independent_same_label_groups_cannot_be_merged_or_silently_cleared(self):
        actor=self.actor();first='research_img:111111111111';second='research_img:222222222222'
        self.complete(actor,[first])
        with db.tx() as cur:
            # A second actual result identity, with the same human label, is a separate group.
            research.record_completion(cur,{'id':db.ident(),'conversation_id':actor[0],'turn_id':actor[2],
                'kind':'image_search','payload':{'task_type':'character_art'}},{'images':[{'ref_token':second}]})
        with self.assertRaisesRegex(ValueError,'分别展示'):self.card(actor,[first,second])
        card=self.card(actor,[first]);self.decide(actor,card,selected_ids=['0'])
        with self.assertRaisesRegex(ValueError,'明确跳过'):self.require(actor)
        card=self.card(actor,[second]);self.decide(actor,card,action='decline',selected_ids=[]);self.require(actor)

    @research_evidence({'media.finish': 1, 'interactions.create': 1, 'interactions.respond': 2})
    def test_concurrent_clicks_commit_only_one_exact_selection(self):
        actor=self.actor();tokens=['research_img:111111111111','research_img:222222222222']
        self.complete(actor,tokens);card=self.card(actor,tokens);barrier=Barrier(2)
        def click(key):
            barrier.wait(timeout=10)
            try:return self.decide(actor,card,selected_ids=[key])
            except ValueError:return None
        with ThreadPoolExecutor(max_workers=2) as pool:rows=list(pool.map(click,['0','1']))
        winner=next(row for row in rows if row)
        self.assertEqual(sum(row is not None for row in rows),1)
        with db.tx() as cur:
            cur.execute('SELECT ref_token FROM research_selection_candidates WHERE conversation_id=%s AND selected=1 AND usable=1 LIMIT 3',(actor[0],))
            self.assertEqual([row['ref_token'] for row in cur.fetchall()],[tokens[int(winner['response']['selected_ids'][0])]])

    @research_evidence({'research.require_design': 16})
    def test_design_exact_pack_source_and_layer_exemptions(self):
        token='research_img:111111111111';state={'bound_characters':[{'pack_id':'research_111111111111','canonical_name':'同名'}]}
        for stage in ('add_ref_image','add_design_image'):
            payload={'replaces_pack_id':'research_111111111111','title':'场景也不能靠名字豁免'}
            with self.assertRaisesRegex(ValueError,'纯文生图'):research.require_design({'stage':stage,'payload':payload},state)
            with self.assertRaisesRegex(ValueError,'纯文生图'):research.require_design({'stage':'batch','payload':{'ops':[{'stage':stage,'payload':payload}]}},state)
            with self.assertRaisesRegex(ValueError,'纯文生图'):research.require_design({'stage':stage,'payload':{**payload,'source_refs':['research_img:222222222222']}},state)
            research.require_design({'stage':stage,'payload':{**payload,'source_refs':[token]}},state)
            research.require_design({'stage':stage,'payload':{'source_refs':[token]}},state)
            for layer in ('scene','style','prop'):research.require_design({'stage':stage,'payload':{**payload,'layer_role':layer}},state)

    @research_evidence({'research.available_budget': 3})
    def test_pending_budget_does_not_count_preserved_completed_history(self):
        actor=self.actor()
        with db.tx() as cur:
            for index in range(research.MAX_GROUPS+8):
                group=db.ident()
                cur.execute("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','selected')",(group,actor[0],db.ident(),actor[2]))
            research.available_budget(cur,actor[0])
            cur.execute("UPDATE research_selection_groups SET state='pending' WHERE conversation_id=%s",(actor[0],))
            with self.assertRaisesRegex(ValueError,'达到上限'):research.available_budget(cur,actor[0])
            cur.execute("UPDATE research_selection_groups SET state='skipped' WHERE conversation_id=%s",(actor[0],))
            research.available_budget(cur,actor[0])

    @research_evidence({'media.finish': 2, 'interactions.create': 2, 'interactions.respond': 3, 'media.submit': 1, 'research.require_plan': 2})
    def test_partial_refresh_replaces_exact_group_and_old_revision_cannot_select(self):
        actor=self.actor();tokens=['research_img:111111111111','research_img:222222222222']
        self.complete(actor,tokens);card=self.card(actor,tokens,allow_refresh=True)
        # Finish the original fixture input and drain its actual media continuation.
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(actor[2],))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s',(actor[0],))
        conversation,turn=turns.claim();turns.finish(conversation,turn)
        response=self.decide(actor,card,action='refresh',selected_ids=['0'])
        conversation,turn=turns.claim();self.assertEqual(turn['id'],response['turn_id'])
        media.submit(actor[0],conversation['lease'],turn['id'],'image_search',None,{'query':'same subject','task_type':'character_art'})
        turns.finish(conversation,turn)
        job=media.claim('discovery');media.finish(job,result={'images':[{'ref_token':'research_img:333333333333'}]})
        conversation,turn=turns.claim();new_actor=(actor[0],actor[1],turn['id'],conversation['lease'])
        updated=self.card(new_actor,['research_img:333333333333'],refresh_of=card['id'],expected_revision=2)
        self.assertEqual([item['ref_token'] for item in updated['options']],['research_img:333333333333',tokens[1]])
        self.assertNotEqual(updated['research_group_id'],card['research_group_id'])
        with self.assertRaisesRegex(ValueError,'版本'):self.decide(actor,card,selected_ids=['0'])
        self.decide(new_actor,updated,selected_ids=['1'])
        self.require(new_actor,args={'source_refs':[tokens[1]]})
        with self.assertRaisesRegex(ValueError,'尚未由用户确认'):self.require(new_actor,args={'source_refs':[tokens[0]]})
        with db.tx() as cur:
            cur.execute('SELECT state,replaced_by FROM research_selection_groups WHERE group_id=%s',(card['research_group_id'],))
            self.assertEqual(cur.fetchone(),{'state':'replaced','replaced_by':updated['research_group_id']})

    @research_evidence({'media.finish': 1})
    def test_group_candidate_index_is_used_amid_large_preserved_history(self):
        actor=self.actor();token='research_img:111111111111';self.complete(actor,[token])
        with db.tx() as cur:
            rows=[];groups=[]
            for index in range(3000):
                group=db.ident();rows.append((actor[0],group,'research_img:'+format(index+100,'012x'),0))
                groups.append((group,actor[0],db.ident(),actor[2]))
            cur.executemany("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','selected')",groups)
            cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token,usable) VALUES(%s,%s,%s,%s)',rows)
            cur.execute('EXPLAIN SELECT group_id,ref_token,selected FROM research_selection_candidates WHERE conversation_id=%s AND ref_token=%s AND usable=1 AND is_deleted=0 ORDER BY id LIMIT 2',(actor[0],token))
            plan=cur.fetchone();self.sql_plans={'candidate_token':plan};self.assertEqual(plan['key'],'idx_research_candidate_token');self.assertLessEqual(plan['rows'],2)
            cur.execute("EXPLAIN SELECT group_id FROM research_selection_groups WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 1",(actor[0],))
            plan=cur.fetchone();self.sql_plans['pending_group']=plan;self.assertEqual(plan['key'],'idx_research_group_pending')
            cur.execute('SELECT group_id FROM research_selection_candidates WHERE conversation_id=%s AND ref_token=%s AND usable=1 AND is_deleted=0 ORDER BY id LIMIT 2',(actor[0],token))
            self.assertEqual(len(cur.fetchall()),1)

    @research_evidence({'media.finish': 2})
    def test_finish_rollback_preserves_original_running_job_and_replays_no_search(self):
        actor=self.actor();job=media.claim('discovery');result={'images':[{'ref_token':'research_img:111111111111'}]}
        with patch.object(media,'publish',side_effect=RuntimeError('owned_finish_rollback')):
            with self.assertRaisesRegex(RuntimeError,'owned_finish_rollback'):media.finish(job,result=result)
        with db.tx() as cur:
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'status':'running','lease':job['lease']})
            cur.execute('SELECT id FROM research_selection_groups WHERE conversation_id=%s LIMIT 1',(actor[0],))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(media.finish(job,result=result),'completed')
        with db.tx() as cur:
            cur.execute('SELECT discovery_job_id FROM research_selection_groups WHERE conversation_id=%s LIMIT 2',(actor[0],))
            self.assertEqual(cur.fetchall(),[{'discovery_job_id':job['id']}])

    @research_evidence({'media.finish': 2, 'media.submit': 3})
    def test_concurrent_search_admission_reserves_one_job_with_two_group_headroom(self):
        actor=self.actor();self.complete(actor,[])
        with db.tx() as cur:
            cur.executemany("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,state) VALUES(%s,%s,%s,%s,'image','pending')",
                [(db.ident(),actor[0],db.ident(),actor[2]) for _ in range(research.MAX_GROUPS-2)])
        barrier=Barrier(2)
        def submit(index):
            barrier.wait(timeout=10)
            try:return media.submit(actor[0],actor[3],actor[2],'image_search',None,{'query':'subject '+str(index)})
            except ValueError as error:
                self.assertIn('媒体任务',str(error));return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(submit,[1,2]))
        self.assertEqual(sum(row is not None for row in results),1)
        job=media.claim('discovery');media.finish(job,result={'images':[{'ref_token':'research_img:111111111111'}]})
        with db.tx() as cur:
            cur.execute("SELECT group_id FROM research_selection_groups WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 129",(actor[0],))
            self.assertEqual(len(cur.fetchall()),research.MAX_GROUPS-1)
        with self.assertRaisesRegex(ValueError,'达到上限'):media.submit(actor[0],actor[3],actor[2],'image_search',None,{'query':'third'})

    @research_evidence({'research.require_plan': 4})
    def test_malformed_batch_fails_as_input_without_sql_or_side_effect(self):
        for args in ({'stage':'batch','payload':[]},{'stage':'batch','payload':{'operations':['bad']}},
                     {'stage':'batch','payload':{'operations':[{'stage':'add_ref_image','payload':4}]}},
                     {'stage':'batch','payload':{'operations':[{}]*65}}):
            with self.assertRaises(ValueError):research.require_plan(None,'unused','plan_patch',args)

    @research_evidence({'media.finish': 2, 'deletion.process_one': 3})
    def test_deletion_archives_bounded_projection_and_late_finish_cannot_reopen_it(self):
        from shared import conversation_deletion as deletion
        actor=self.actor();self.complete(actor,['research_img:111111111111'])
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(actor[0],))
            deletion.enqueue(cur,actor[0])
            cur.execute("UPDATE conversation_deletion_jobs SET table_name='research_selection_groups' WHERE conversation_id=%s",(actor[0],))
        for _ in range(3):self.assertTrue(deletion.process_one())
        with db.tx() as cur:
            for table in ('research_selection_groups','research_selection_candidates'):
                cur.execute('SELECT is_deleted FROM '+table+' WHERE conversation_id=%s ORDER BY id LIMIT 13',(actor[0],))
                rows=cur.fetchall();self.assertTrue(rows);self.assertTrue(all(row['is_deleted'] for row in rows))
        other=self.actor();job=media.claim('discovery')
        with db.tx() as cur:cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(other[0],))
        media.finish(job,result={'images':[{'ref_token':'research_img:222222222222'}]})
        with db.tx() as cur:
            cur.execute('SELECT id FROM research_selection_groups WHERE conversation_id=%s LIMIT 1',(other[0],))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(job['id'],));finished=cur.fetchone()
            self.assertEqual(finished['status'],'completed');self.assertNotIn('research_groups',db.decode(finished['result']))
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='media' LIMIT 1",(other[0],))
            self.assertIsNone(cur.fetchone())

    @research_evidence({'research.discover_groups': 2})
    def test_real_result_shape_separates_video_and_excludes_incidental_covers(self):
        videos=[{'ref_id':'ref_a','cover_ref_token':'research_img:111111111111'}]
        result={'mode':'search','requires_user_confirmation':True,'video_candidates':videos,
                'preview_images':[{'ref_token':'research_img:111111111111'},{'ref_token':'research_img:222222222222'}]}
        self.assertEqual(research.discover_groups('reference_discover',{},result),[('video',['research_ref:ref_a'])])
        self.assertEqual(research.discover_groups('reference_discover',{'task_type':'scene_env'},result),
                         [('video',['research_ref:ref_a']),('image',['research_img:222222222222'])])


    @research_evidence({'media.finish':1,'research.require_plan':2,'interactions.create':1,'interactions.respond':1})
    def test_probe_excludes_implicit_use_and_adopts_only_clicked_video(self):
        from shared.discovery_contract import validate_options
        args = {'probe':True,'subject':'角色（作品甲）','query':'角色'}
        with self.assertRaisesRegex(ValueError,'direct_analyze'):
            validate_options({**args,'direct_analyze':True},images=False)
        actor = self.actor()
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='reference_discover',payload=%s WHERE conversation_id=%s",
                        (db.encode(validate_options(args,images=False)),actor[0]))
        job = media.claim('discovery')
        media.finish(job,result={'mode':'search','requires_user_confirmation':True,
                                 'video_candidates':[{'ref_id':'ref_a'},{'ref_id':'ref_b'}]})
        self.require(actor)
        with self.assertRaisesRegex(ValueError,'尚未由用户确认'):
            self.require(actor,args={'research_ref_id':'ref_a'})
        with db.tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(job['id'],))
            group=db.decode(cur.fetchone()['result'])['research_groups'][0]
            self.assertTrue(group['probe'])
            self.assertEqual(group['subject'],args['subject'])
            cur.execute('SELECT ref_id FROM reference_candidates WHERE conversation_id=%s',(actor[0],))
            self.assertFalse(cur.fetchall())
            card=interactions.create(cur,actor[0],actor[2],actor[3],{
                'gate_type':'reference_select','media_modality':'video','title':'确认采用',
                'research_group_id':group['group_id'],
                'options':[{'id':k,'label':k,'ref_token':'research_ref:ref_'+k} for k in 'ab']},
                workspace=db.fingerprint({}),resolved={k:{'media':[{'kind':'source','url':'https://www.bilibili.com/video/BVTEST'}]} for k in 'ab'})
        self.decide(actor,card)
        with db.tx() as cur:
            cur.execute('SELECT ref_id FROM reference_candidates WHERE conversation_id=%s',(actor[0],))
            self.assertEqual([row['ref_id'] for row in cur.fetchall()],['ref_a'])

    @research_evidence({'media.finish':1,'research.record_completion':4})
    def test_subject_research_preserves_qualified_roles_and_empty_receipt(self):
        actor=self.actor()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET payload=%s WHERE conversation_id=%s',
                        (db.encode({'subject':'Ａ（作品甲）'}),actor[0]))
        job,result,_=self.complete(actor,['research_img:111111111111'])
        original=result['research_groups'][0]['group_id']
        with db.tx() as cur:
            for subject,images in [('A(作品乙)',True),('a(作品甲)',False),('a(作品甲)',True)]:
                replacement=research.record_completion(cur,{**job,'id':db.ident(),'payload':{'subject':subject}},
                    {'images':[{'ref_token':'research_img:222222222222'}] if images else []})
                cur.execute('SELECT state,replaced_by FROM research_selection_groups WHERE group_id=%s',(original,))
                row=cur.fetchone()
                if images and subject=='a(作品甲)':
                    self.assertEqual(row,{'state':'replaced','replaced_by':replacement['research_groups'][0]['group_id']})
                else:
                    self.assertEqual(row['state'],'pending')


if __name__=='__main__':unittest.main(verbosity=2)
