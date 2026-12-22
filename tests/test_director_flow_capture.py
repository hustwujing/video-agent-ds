import unittest
from unittest.mock import Mock
from director_flow_capture import reviewed_calls
from real_catalog_reply import catalog_reply


class FlowTests(unittest.TestCase):
    def test_restart_requires_new_instances_and_only_the_second_reply(self):
        from run_real_user_chaos_matrix import DSH_SERVICES, verify_resume
        old = dict(zip(DSH_SERVICES, ('a','b','c')))
        new = dict(zip(DSH_SERVICES, ('d','e','f')))
        turns = [dict(id='one'),dict(id='two')]
        first = dict(kind='assistant.message', turn_id='one', payload=dict(text='珊瑚'))
        second = dict(first, turn_id='two')
        verify_resume(old,new,'one','two',turns,[first,second])
        for instances, rows, responses in (
                (dict(new, **{DSH_SERVICES[0]:'a'}),turns,[second]),
                (new,turns[::-1],[second]), (new,turns,[first]),
                (new,turns,[first,dict(second,payload=dict(text='没有记住'))]),
                (new,turns,[dict(second,kind='turn.failed')])):
            with self.assertRaises(ValueError):
                verify_resume(old,instances,'one','two',rows,responses)

    def test_tool_lifecycle_and_original_owner(self):
        def event(name, n, edge, state):
            return dict(source_id='dsh', event='mcp.'+edge, operation=name, outcome=state,
                        identities=dict(call_id=name, turn_id='turn'), line=n, sha256=str(n))
        rows = [event('ask_user',1,'start','started'),event('ask_user',2,'end','completed'),
                event('plan_init',3,'start','started'),event('plan_init',4,'end','completed')]
        def review(data):
            return reviewed_calls(data, {'dsh':'dsh'}, 'user_complex_plan_only', {'turn':'completed'})
        self.assertEqual(len(review(rows)),2)
        for invalid in (rows[1:],rows[2:],rows[2:]+rows[:2],rows+rows,
                        rows[:3]+[dict(rows[3],source_id='api')],rows[:3]+[dict(rows[3],outcome='failed')]):
            with self.assertRaises(ValueError):
                review(invalid)

    def test_context_reads_are_specific_to_the_original_turn_and_task(self):
        for selector, name in [('user_conflicting_requirements', 'run_list'),
                               ('user_wrong_type_attachment', 'asset_list')]:
            def review(operation, turn='original'):
                rows = [dict(source_id='dsh', event='mcp.' + edge, operation=operation, outcome=outcome,
                             identities=dict(call_id='read', turn_id=turn), line=i, sha256=str(i))
                        for i, (edge, outcome) in enumerate([('start', 'started'), ('end', 'completed')], 1)]
                return reviewed_calls(rows, {'dsh': 'dsh'}, selector, {'original': 'completed'})
            self.assertEqual(review(name)[0]['name'], name)
            with self.assertRaises(ValueError):
                review(name, 'another')
            for forbidden in ('plan_init', 'run_generation', 'request_approval'):
                with self.assertRaises(ValueError):
                    review(forbidden)

    def test_audit_callback_cannot_submit_another_review_or_generation(self):
        def review(name):
            rows = [dict(source_id='dsh',event='mcp.'+edge,operation=name,outcome=outcome,
                         identities=dict(call_id='call',turn_id='turn'),line=n,sha256=str(n))
                    for n,(edge,outcome) in enumerate([('start','started'),('end','completed')],1)]
            return reviewed_calls(rows, {'dsh':'dsh'}, 'exact_reference_video_audit', {'turn':'completed'})
        for name in ('asset_list','ask_user','run_get'):
            self.assertEqual(review(name)[0]['name'],name)
        for name in ('video_read','video_generate','agent_edit'):
            with self.assertRaises(ValueError):
                review(name)

    def test_card_is_selected_only_for_exact_default_variant(self):
        item = dict(id='one',ref_token='char:char_genshin_hutao',media=[dict(kind='image',url='./preview')])
        card = dict(id='gate',status='pending',gate_type='catalog_assets',media_modality='image',
                    selection_mode='multi',revision=7,options=[item])
        client = Mock(cid='owned')
        receipt = dict(id='gate',status='answered',response=dict(selected_ids=['one']),turn_id='original')
        client.call.side_effect = [(200,dict(items=[card])),(202,receipt)]
        self.assertEqual(catalog_reply(client),receipt)
        self.assertEqual(client.call.call_args.args[2]['revision'],7)
        self.assertEqual(client.last_turn_id,'original')
        client.wait_idle.assert_called_once()
        for options in ([], [item,item], [dict(item,ref_token=item['ref_token']+'#other')], [dict(item,media=[])]):
            client = Mock(cid='owned')
            client.call.return_value = (200,dict(items=[dict(card,options=options)]))
            with self.assertRaises(AssertionError):
                catalog_reply(client)
            client.call.assert_called_once()
