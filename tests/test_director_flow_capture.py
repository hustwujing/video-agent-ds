import unittest
from unittest.mock import Mock
from director_flow_capture import reviewed_calls
from real_catalog_reply import catalog_reply


class FlowTests(unittest.TestCase):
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
