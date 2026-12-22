"""Real queue, durable search handoff, DSH and the original card revision."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))

import check_v4_interactions as original
from shared import db, media, turns, interactions
from tools import BY_NAME, Tools, _refresh_spec


class HostRefresh(unittest.TestCase):
    def setUp(self):
        original.Interactions.setUp(self)
        from run_pagination_check import owned_redis
        self.enterContext(owned_redis())

    cleanup = original.Interactions.cleanup
    job = original.Interactions.job
    actor = original.Interactions.actor
    create = original.Interactions.create
    decide = original.Interactions.decide
    refresh_actor = original.Interactions.refresh_actor

    def callback(self):
        actor, card, conversation, turn = self.refresh_actor(['a'])
        media.submit(actor[0], conversation['lease'], turn['id'], 'image_search', None, {'query':'sky'})
        turns.finish(conversation, turn)
        media.finish(media.claim('discovery'), result={'images':[]})
        current, receipt = turns.claim()
        host = Tools(current, receipt, Path('.'), store=object())
        host.request = db.decode(receipt['payload'])
        return card, host, dict(gate_type='clarify_choice', title='换一批',
                                options=[dict(id='a',label='新的方向')])

    def test_omitted_fields_use_original_gate_and_keep_unselected_options(self):
        card, host, args = self.callback()
        updated = host.ask_user(args)
        self.assertEqual((updated['id'],updated['revision'],updated['refresh_count']),(card['id'],2,1))
        self.assertEqual([o['label'] for o in updated['options']],['新的方向','方向乙'])
        self.assertNotIn('refresh_of',args)
        self.assertEqual(updated,host.ask_user(dict(args,refresh_of=card['id'],expected_revision=2)))
        with self.assertRaisesRegex(ValueError,'刷新'):
            host.ask_user(dict(args,title='迟到的回复'))
        with db.tx() as cur:
            self.assertEqual(len(interactions.page(cur,host.cid)['items']),1)

    def test_conflict_and_late_callback_never_create_new_card(self):
        card, host, args = self.callback()
        for wrong in [dict(refresh_of=db.ident()),dict(expected_revision=True),dict(expected_revision=1),
                      dict(selection_mode='multi'),dict(options=[dict(id='b',label='误改')])]:
            with self.assertRaisesRegex(ValueError,'刷新'):
                host.ask_user(dict(args,**wrong))
        with db.tx() as cur:
            self.assertEqual(interactions._read(cur,host.cid,card['id'])['state'],'refreshing')
            cur.execute('UPDATE interaction_gates SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE gate_id=%s',
                        (card['id'],))
        with self.assertRaisesRegex(ValueError,'刷新'):
            host.ask_user(args)
        with db.tx() as cur:
            cur.execute('SELECT gate_id FROM interaction_gates WHERE conversation_id=%s LIMIT 2',(host.cid,))
            self.assertEqual([row['gate_id'] for row in cur.fetchall()],[card['id']])

    def test_real_image_callback_replaces_only_the_source_group(self):
        from check_v6_research_selection import ResearchSelection
        actor = self.actor()
        old = ['research_img:111111111111','research_img:222222222222']
        ResearchSelection.complete(self,actor,old)
        first = ResearchSelection.card(self,actor,old,allow_refresh=True)
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(actor[2],))
            cur.execute("UPDATE conversations SET lease=NULL,lease_until=NULL WHERE id=%s",(actor[0],))
        turns.finish(*turns.claim())
        self.decide(actor,first,action='refresh',selected_ids=[])
        conversation,turn = turns.claim()
        media.submit(actor[0],conversation['lease'],turn['id'],'image_search',None,{'query':'sky'})
        turns.finish(conversation,turn)
        token = 'research_img:333333333333'
        media.finish(media.claim('discovery'),result={'images':[{'ref_token':token}]})
        conversation,turn = turns.claim()
        payload = db.decode(turn['payload'])
        replacement = _refresh_spec(turn['source'], payload, dict(gate_type='reference_select',
            title='换一批',options=[dict(id='0',label='新候选',ref_token=token)]))
        with db.tx() as cur:
            updated = interactions.create(cur,actor[0],turn['id'],conversation['lease'],replacement,
                workspace=db.fingerprint({}),resolved={'0':{'media':[{'kind':'image','url':'./test.png'}]}})
            cur.execute('SELECT state,replaced_by FROM research_selection_groups WHERE group_id=%s',
                        (first['research_group_id'],))
            self.assertEqual(cur.fetchone(),dict(state='replaced',replaced_by=updated['research_group_id']))
        self.assertEqual((updated['id'],updated['revision']),(first['id'],2))
        self.assertNotEqual(first['research_group_id'],updated['research_group_id'])
        with self.assertRaisesRegex(ValueError,'版本'):
            self.decide(actor,first,selected_ids=['0'])

    def test_cancelled_callback_and_lost_lease(self):
        _, host, args = self.callback()
        lease = host.lease
        host.lease = db.ident()
        with self.assertRaises(db.LeaseLost):
            host.ask_user(args)
        host.lease = lease
        with db.tx() as cur:
            turns.cancel(cur, host.cid, host.turn)
        from shared.errors import Cancelled
        with self.assertRaises(Cancelled):
            host.ask_user(args)


class Binding(unittest.TestCase):
    def test_image_callback_uses_trusted_owner_input_only(self):
        ctx = dict(id='a'*32,revision=2,action='refresh',
                   refresh_spec=dict(gate_type='reference_select',selection_mode='multi',
                                     allow_refresh=True,media_modality='image'))
        args = dict(gate_type='reference_select',title='新一批')
        for source, request in [('interaction',ctx),('media',dict(interaction_refresh=ctx))]:
            bound = _refresh_spec(source,request,args)
            self.assertEqual(bound['refresh_of'],ctx['id'])
            self.assertEqual(bound['expected_revision'],2)
            self.assertEqual(bound['selection_mode'],'multi')
        self.assertIn('换批时省略', BY_NAME['ask_user']['properties']['run_id']['description'])
        for source in ('interaction', 'media'):
            original = dict(ctx, refresh_spec=dict(ctx['refresh_spec'], run_id='e'*32))
            payload = original if source == 'interaction' else dict(interaction_refresh=original)
            self.assertEqual(_refresh_spec(source, payload, args)['run_id'], 'e'*32)
            with self.assertRaisesRegex(ValueError, '删除 run_id'):
                _refresh_spec(source, payload, dict(args, run_id='f'*32))
        request = dict(interaction_refresh=ctx, result=dict(research_groups=[
            dict(modality='video',group_id='c'*32), dict(modality='image',group_id='b'*32)]))
        self.assertEqual(_refresh_spec('media',request,args)['research_group_id'],'b'*32)
        with self.assertRaisesRegex(ValueError,'搜索组'):
            _refresh_spec('media',request,dict(args,research_group_id='c'*32))
        self.assertEqual(_refresh_spec('user',dict(interaction_refresh=ctx),args),args)
        self.assertEqual(_refresh_spec('media',dict(result=dict(interaction_refresh=ctx)),args),args)
        for key in ('gate_type', 'media_modality', 'selection_mode', 'run_id'):
            with self.assertRaisesRegex(ValueError, key + '.*refresh_spec') as caught:
                _refresh_spec('media', request, dict(args, **{key: 'untrusted-value'}))
            self.assertNotIn('untrusted-value', str(caught.exception))
        clarify = dict(gate_type='clarify_choice',title='补充信息')
        self.assertEqual(_refresh_spec('media',dict(interaction_refresh=ctx,result={'images':[]}),clarify),clarify)
        with self.assertRaisesRegex(ValueError,'刷新'):
            _refresh_spec('media',dict(interaction_refresh=ctx,result={'images':[{}]}),clarify)
