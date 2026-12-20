"""Actual SQL consent boundaries; no model or paid requests."""
import unittest

import check_v4_interactions as card_cases
from shared import db, interactions, script_confirmation as scripts
from shared.script_contract import validate_edits


class ScriptConfirmation(unittest.TestCase):
    setUp = card_cases.Interactions.setUp
    cleanup = card_cases.Interactions.cleanup
    job = card_cases.Interactions.job
    actor = card_cases.Interactions.actor
    decide = card_cases.Interactions.decide

    def plan(self, actor, version=1, **doc):
        state = {'run_id': 'demo', 'plan_version': version, 'script_doc': {
            'title': '我的剧本', 'cast_list': [], 'shots_outline': [{'shot_id': 's1','dialogue': '你好'}], **doc}}
        prepared = scripts.prepare(state)
        with db.tx() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (actor[0],))
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',
                        (db.encode({'runs/demo/run_state.json': {'sha256': str(version)}}), actor[0]))
            scripts.sync(cur, actor[0], prepared)
        return prepared

    def card(self, actor):
        with db.tx() as cur:
            current = scripts.read(cur, actor[0], 'demo')
            cur.execute('SELECT workspace FROM conversations WHERE id=%s', (actor[0],))
            workspace = db.fingerprint(db.decode(cur.fetchone()['workspace']))
            return interactions.create(cur, actor[0], actor[2], actor[3], {
                'gate_type': 'script_confirm', 'title': '确认剧本', 'run_id': 'demo'}, workspace=workspace, resolved=current)

    def test_paid_authority_does_not_imply_creative_confirmation(self):
        actor = self.actor(); self.plan(actor)
        with db.tx() as cur:
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status) VALUES(%s,%s,'demo','design',%s,'已授权','{}','approved')",
                        (db.ident(), actor[0], db.ident()))
            with self.assertRaises(ValueError): scripts.require_confirmed(cur, actor[0], 'demo')

    def test_script_confirmation_never_creates_paid_approval(self):
        actor = self.actor(); self.plan(actor); card = self.card(actor)
        self.decide(actor, card, action='confirm', selected_ids=[])
        with db.tx() as cur:
            self.assertTrue(scripts.require_confirmed(cur, actor[0], 'demo')['script_confirmed'])
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (actor[0],))
            self.assertIsNone(cur.fetchone())

    def test_edit_invalidates_and_old_card_cannot_confirm_new_version(self):
        actor = self.actor(); self.plan(actor); card = self.card(actor)
        self.decide(actor, card, action='confirm', selected_ids=[])
        self.plan(actor, 2, title='新版')
        with db.tx() as cur:
            with self.assertRaises(ValueError): scripts.require_confirmed(cur, actor[0], 'demo')
        latest = self.card(actor)
        self.plan(actor, 3)
        with self.assertRaisesRegex(ValueError, '版本'):
            self.decide(actor, latest, action='confirm', selected_ids=[])

    def test_workspace_artifacts_do_not_invalidate_same_script(self):
        actor = self.actor(); self.plan(actor); card = self.card(actor)
        self.decide(actor, card, action='confirm', selected_ids=[])
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',
                        (db.encode({'runs/demo/run_state.json': {}, 'new-output.mp4': {}}), actor[0]))
            self.assertTrue(scripts.require_confirmed(cur, actor[0], 'demo')['script_confirmed'])

    def test_model_can_edit_copy_but_cannot_write_consent_or_routes(self):
        actor = self.actor()
        self.plan(actor)
        with db.tx() as cur:
            before = scripts.read(cur, actor[0], 'demo')
        for value in ({'confirmed': True}, {'shots_outline': [{'shot_id': 's1', 'dialogue': '新台词', 'duration_sec': 99}]},
                      {'video_specs': {'aspect_ratio': '9:16'}}, {'title': 'x' * 161}):
            with self.assertRaises(ValueError): validate_edits(value)
        self.assertEqual(validate_edits({'shots_outline': [{'shot_id': 's1', 'dialogue': '新的台词'}]})['shots_outline'][0]['dialogue'], '新的台词')

        with db.tx() as cur:
            self.assertEqual(scripts.read(cur, actor[0], 'demo'), before)
            self.assertFalse(before['script_confirmed'])

    def test_identical_plan_sync_keeps_user_confirmation(self):
        actor = self.actor(); self.plan(actor); card = self.card(actor)
        self.decide(actor, card, action='confirm', selected_ids=[])
        self.plan(actor)
        with db.tx() as cur:
            self.assertTrue(scripts.require_confirmed(cur, actor[0], 'demo')['script_confirmed'])

    def test_original_dialogue_and_cast_are_preserved_in_card(self):
        actor = self.actor(); prepared = self.plan(actor, cast_list=[{'name': '角色甲','role':'主角','ref_token':'char:demo',
                                                                   'local_path':'/private/secret','url':'https://example.test'}])
        card = self.card(actor)
        self.assertEqual(card['script_doc'], prepared['script_doc'])
        self.assertNotIn('local_path', card['script_doc']['cast_list'][0])
        self.assertEqual(card['script_doc']['shots_outline'][0]['dialogue'], '你好')

    def test_view_uses_sql_consent_and_rejects_stale_plan(self):
        actor = self.actor(); self.plan(actor)
        with db.tx() as cur:
            current = scripts.decorate(cur, actor[0], {'run_id': 'demo', 'plan_version': 1, 'script_confirmed': True})
            self.assertFalse(current['script_confirmed'], 'model flag must not authorize the view')
            with self.assertRaisesRegex(ValueError, '更新'):
                scripts.decorate(cur, actor[0], {'run_id': 'demo', 'plan_version': 2})
        self.decide(actor, self.card(actor), action='confirm', selected_ids=[])
        with db.tx() as cur:
            self.assertTrue(scripts.decorate(cur, actor[0], {'run_id': 'demo', 'plan_version': 1})['script_confirmed'])
            with self.assertRaises(ValueError):
                scripts.decorate(cur, db.ident(), {'run_id': 'demo', 'plan_version': 1})

    def test_edit_receipt_preserves_exact_copy_without_confirming(self):
        actor = self.actor(); prepared = self.plan(actor); card = self.card(actor); request = db.ident()
        edits = {'title': '新的标题', 'shots_outline': [{'shot_id': 's1', 'dialogue': '角色甲：新的台词'}]}
        first = self.decide(actor, card, request, action='edit', selected_ids=[], script_edits=edits)
        self.assertEqual(first, self.decide(actor, card, request, action='edit', selected_ids=[], script_edits=edits))
        self.assertEqual(first['response']['script_edits'], edits)
        with db.tx() as cur:
            cur.execute('SELECT source,payload FROM turns WHERE id=%s', (first['turn_id'],))
            turn = cur.fetchone(); payload = db.decode(turn['payload'])
            self.assertEqual(turn['source'], 'interaction')
            self.assertEqual(payload['script_edits'], edits)
            self.assertEqual(payload['script_version'], prepared['content_hash'])
            self.assertFalse(scripts.read(cur, actor[0], 'demo')['script_confirmed'])
            self.assertEqual(scripts.read(cur, actor[0], 'demo')['script_doc']['title'], '我的剧本')
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (actor[0],))
            self.assertIsNone(cur.fetchone())
        with self.assertRaisesRegex(ValueError, '已处理'):
            self.decide(actor, card, action='confirm', selected_ids=[])

    def test_edit_rejects_stale_foreign_shots_and_authorization_fields(self):
        actor = self.actor(); self.plan(actor); card = self.card(actor)
        for edits in ({'shots_outline': [{'shot_id': 'foreign', 'dialogue': '坏修改'}]}, {'confirmed': True}, {}):
            with self.assertRaises(ValueError):
                self.decide(actor, card, action='edit', selected_ids=[], script_edits=edits)
        self.plan(actor, 2, title='实际内容已修改')
        with self.assertRaisesRegex(ValueError, '版本'):
            self.decide(actor, card, action='edit', selected_ids=[], script_edits={'title': '旧版修改'})

    def test_revision_only_change_preserves_creative_consent(self):
        actor=self.actor();original=self.plan(actor)
        self.decide(actor,self.card(actor),action='confirm',selected_ids=[])
        updated=self.plan(actor,2)
        self.assertEqual(original['content_hash'],updated['content_hash'])
        with db.tx() as cur:
            model=scripts.decorate(cur,actor[0],{'run_id':'demo','plan_version':2})
            self.assertTrue(model['script_confirmed'])


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(ScriptConfirmation)
    unittest.main(verbosity=2)
