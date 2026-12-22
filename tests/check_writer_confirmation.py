"""Exact writer consent via real DSH/SQL/CLI cards; model is explicitly injected."""
from unittest.mock import patch
import unittest

import check_real_machine_expansion as lab
from todos_writer_evidence import handoff
import check_scriptwriter_tools as fixtures
from shared import db, interactions, library_paths
from shared.errors import OperationError


class WriterConfirmation(lab.RealMySQL):
    setUp = fixtures.WriterTools.setUp
    tool = fixtures.WriterTools.tool
    workspace = fixtures.WriterTools.workspace
    response = fixtures.WriterTools.response
    model = fixtures.WriterTools.model

    def draft(self, tool):
        with self.model():
            return tool.call('script_writer_a2a', fixtures.CREATE)

    def card(self, tool, draft):
        return tool.call('ask_user', {'gate_type': 'script_confirm', 'title': '请确认原稿',
            'script_task_id': draft['task_id'], 'script_version': draft['artifact_version']})

    def reply(self, card, *, action='confirm', request_id=None, edits=None, owner=None):
        body = {'request_id': request_id or db.ident(), 'revision': card['revision'], 'action': action}
        if edits is not None:
            body['script_edits'] = edits
        with db.tx() as cur:
            return interactions.respond(cur, self.cid, owner or self.uid, card['id'], body)

    def consent(self, task):
        with db.tx() as cur:
            cur.execute('SELECT confirmed_hash,confirmed_artifact_version,content_hash,confirmation_gate_id '
                        'FROM scriptwriter_tasks WHERE task_id=%s', (task,))
            return cur.fetchone()

    @handoff('create ask_user reply revise get')
    def test_revision_refresh_requires_exact_user_card_and_keeps_original_snapshot(self):
        from shared import agent_builtin_profiles as builtin, agent_settings
        import json
        chosen = next(row['reference'] for row in builtin.entries('script_writer') if row['name']=='anime_comedy')
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('refresh-original')
            draft = self.draft(tool)
            card = tool.call('ask_user', {'gate_type':'script_confirm','title':'确认','allow_custom':True,
                'script_task_id':draft['task_id'],'script_version':draft['artifact_version']})
            agent_settings.save_selection(self.uid,self.cid,'script_writer',model=None,profile=chosen,
                                          expected_revision=0,request_id=db.ident())
            with db.tx() as cur:
                receipt = interactions.respond(cur,self.cid,self.uid,card['id'],{
                    'action':'custom','text':'调整结尾','request_id':db.ident(),'revision':card['revision'],'refresh_prompt':True})
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s",(receipt['turn_id'],))
                cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s',(receipt['turn_id'],self.cid))
                from shared.turns import input_text
                cur.execute("SELECT payload,source FROM turns WHERE id=%s",(receipt['turn_id'],))
                instruction = input_text(cur.fetchone())
                self.assertNotIn('prompt_selection_hash',instruction)
                self.assertIn('revise',instruction)
            self.tid = receipt['turn_id']
            with self.model() as model:
                revised = self.tool('refresh-consumer').call('script_writer_a2a',{'action':'revise',
                    'task_id':draft['task_id'],'expected_revision':draft['revision'],'feedback':'调整结尾'})
            self.assertIn(json.dumps(builtin.read('script_writer',chosen)['text'],ensure_ascii=False),
                          model.call_args.args[0][0]['content'])
            self.assertEqual(revised['artifact_version'],2)
            self.assertEqual(self.tool('refresh-cold').call('script_writer_a2a',{'action':'get',
                'task_id':draft['task_id'],'artifact_version':1}),draft)

    @handoff('create ask_user reply reply reply')
    def test_confirm_is_exact_idempotent_owner_bound_and_never_paid_authorization(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-confirm')
            draft = self.draft(tool)
            card = self.card(tool, draft)
            self.assertEqual(card['script_artifact'], draft['artifact'])
            self.assertNotIn('run_id', card)
            with self.assertRaisesRegex(ValueError, '对话不存在'):
                self.reply(card, owner=db.ident())
            request = db.ident()
            with db.tx() as cur:
                from shared.director_context import clear_writer
                clear_writer(cur,self.cid)
            first = self.reply(card, request_id=request)
            self.assertEqual(self.reply(card, request_id=request), first)
            consent = self.consent(draft['task_id'])
            self.assertEqual(consent['confirmed_hash'], draft['content_sha256'])
            self.assertEqual(consent['confirmed_artifact_version'], 1)
            self.assertEqual(consent['confirmation_gate_id'], card['id'])
            with db.tx() as cur:
                cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(self.cid,))
                self.assertEqual(cur.fetchone()['writer_task_id'],draft['task_id'])
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())

    @handoff('create ask_user edit reply ask_user reply edit', edits=2)
    def test_new_draft_rejects_stale_card_and_clears_old_confirmation(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-stale')
            draft = self.draft(tool)
            card = self.card(tool, draft)
            changed = tool.call('script_writer_a2a', {'action': 'edit', 'task_id': draft['task_id'],
                'expected_revision': 1, 'dialogue_edits': [{'line_id': 'l1', 'text': '一路平安。'}]})
            with self.assertRaisesRegex(ValueError, '已变化'):
                self.reply(card)
            card = self.card(tool, changed)
            self.reply(card)
            tool.call('script_writer_a2a', {'action': 'edit', 'task_id': draft['task_id'],
                'expected_revision': 2, 'dialogue_edits': [{'line_id': 'l1', 'text': '再见。'}]})
            consent = self.consent(draft['task_id'])
            self.assertIsNone(consent['confirmed_hash'])
            self.assertEqual(consent['confirmed_artifact_version'], 0)

    @handoff('create ask_user reply reply')
    def test_confirmation_and_continuation_rollback_atomically(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-rollback')
            draft = self.draft(tool)
            card = self.card(tool, draft)
            request = db.ident()
            with patch('shared.interactions.db.enqueue', side_effect=RuntimeError('injected queue failure')):
                with self.assertRaises(RuntimeError):
                    self.reply(card, request_id=request)
            self.assertIsNone(self.consent(draft['task_id'])['confirmed_hash'])
            self.assertEqual(self.reply(card, request_id=request)['status'], 'answered')

    @handoff('create ask_user reply reply reply edit', edits=1)
    def test_inline_edit_queues_original_line_ids_and_host_creates_unconfirmed_next_card(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-inline')
            draft = self.draft(tool)
            card = self.card(tool, draft)
            for edits in ({'dialogue_edits': [{'line_id': 'missing', 'text': '不该改'}]}, {'video_specs': {'duration_sec': 99}}):
                with self.assertRaises(ValueError):
                    self.reply(card, action='edit', edits=edits)
            accepted = self.reply(card, action='edit', edits={'dialogue_edits': [{'line_id': 'l1', 'text': '明日再会。'}]})
            with db.tx() as cur:
                cur.execute('SELECT payload FROM turns WHERE id=%s', (accepted['turn_id'],))
                payload = db.decode(cur.fetchone()['payload'])
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s", (accepted['turn_id'],))
                cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (accepted['turn_id'], self.cid))
            self.tid = accepted['turn_id']
            with self.model() as model:
                updated = self.tool('writer-inline-consumer').interaction_edit(payload)
                model.assert_not_called()
            self.assertEqual(updated['script_version'], 2)
            self.assertEqual(updated['script_artifact']['scenes'][0]['dialogue_lines'][0]['text'], '明日再会。')
            self.assertIsNone(self.consent(draft['task_id'])['confirmed_hash'])

    @handoff('create ask_user reply reply edit get', edits=1)
    def test_structural_edit_receipt_and_real_host_continuation_preserve_original(self):
        response = self.response()
        response['artifact']['characters_bible'].append({'slot_id': 'B', 'name': '小白'})
        response['artifact']['scenes'][0]['present_slots'].append('B')
        response['artifact']['scenes'][0]['dialogue_lines'].append({
            'line_id': 'l2', 'slot_id': 'B', 'text': '好。', 'delivery': 'spoken'})
        with library_paths.bound(self.folder / 'templates'), self.model(response) as model:
            tool = self.tool('writer-structure')
            draft = tool.call('script_writer_a2a', fixtures.CREATE)
            card = self.card(tool, draft)
            edits = {'title': '新标题', 'concept_direction': '新方向', 'highlights': ['新亮点'], 'dialogue_ops': [
                {'op': 'update', 'line_id': 'l1', 'slot_id': 'B', 'delivery': 'inner_monologue', 'text': '后会有期。'},
                {'op': 'delete', 'line_id': 'l2'},
                {'op': 'insert', 'scene_id': 's1', 'line_id': 'new1', 'slot_id': 'A', 'delivery': 'spoken', 'text': '等等。'}]}
            request = db.ident()
            accepted = self.reply(card, action='edit', request_id=request, edits=edits)
            self.assertEqual(self.reply(card, action='edit', request_id=request, edits=edits), accepted)
            with db.tx() as cur:
                cur.execute('SELECT payload FROM turns WHERE id=%s', (accepted['turn_id'],))
                payload = db.decode(cur.fetchone()['payload'])
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s", (accepted['turn_id'],))
                cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (accepted['turn_id'], self.cid))
            self.tid = accepted['turn_id']
            consumer = self.tool('writer-structure-consumer')
            updated = consumer.interaction_edit(payload)
            self.assertEqual(model.call_count, 1)
            self.assertEqual(updated['script_version'], 2)
            self.assertEqual(updated['script_artifact']['script_doc']['title'], '新标题')
            lines = updated['script_artifact']['scenes'][0]['dialogue_lines']
            self.assertEqual([(row['line_id'], row['slot_id'], row['delivery']) for row in lines],
                [('l1', 'B', 'inner_monologue'), ('new1', 'A', 'spoken')])
            original = consumer.call('script_writer_a2a', {'action': 'get', 'task_id': draft['task_id'], 'artifact_version': 1})
            self.assertEqual(original['artifact'], draft['artifact'])
            self.assertIsNone(self.consent(draft['task_id'])['confirmed_hash'])
            with db.tx() as cur:
                cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())

    @handoff('create edit', confirmed=False)
    def test_invalid_structural_edit_does_not_reserve_an_operation(self):
        with library_paths.bound(self.folder / 'templates'), self.model() as model:
            tool = self.tool('writer-structure-invalid')
            draft = tool.call('script_writer_a2a', fixtures.CREATE)
            with self.assertRaisesRegex(OperationError, '新增台词必须属于原稿场景') as caught:
                tool.call('script_writer_a2a', {'action': 'edit', 'task_id': draft['task_id'], 'expected_revision': 1,
                    'script_edits': {'dialogue_ops': [{'op': 'insert', 'scene_id': 'missing', 'line_id': 'new1',
                        'slot_id': 'A', 'delivery': 'spoken', 'text': '等等。'}]}})
            self.assertEqual(caught.exception.failure.code, 'invalid_input')
            self.assertEqual(caught.exception.failure.side_effect_state, 'none')
            self.assertEqual(self.consent(draft['task_id'])['content_hash'], draft['content_sha256'])
            with db.tx() as cur:
                cur.execute('SELECT revision FROM scriptwriter_operations WHERE task_id=%s ORDER BY revision LIMIT 3', (draft['task_id'],))
                self.assertEqual([row['revision'] for row in cur.fetchall()], [1])
            self.assertEqual(model.call_count, 1)


if __name__ == '__main__':
    unittest.main()
