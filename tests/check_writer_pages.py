"""Actual CLI/SQL/frozen-object pages; injected writer output, owned API resources."""
import json
from threading import BoundedSemaphore
from unittest.mock import patch
import unittest
from todos_writer_evidence import handoff

import check_real_machine_expansion as lab
import check_writer_confirmation as fixture
import check_scriptwriter_tools as writer_fixture
from shared import db, interactions, library_paths, script_pages


class WriterPages(lab.RealMySQL):
    setUp = fixture.WriterConfirmation.setUp
    tool = fixture.WriterConfirmation.tool
    workspace = fixture.WriterConfirmation.workspace
    response = fixture.WriterConfirmation.response
    model = fixture.WriterConfirmation.model
    card = fixture.WriterConfirmation.card
    reply = fixture.WriterConfirmation.reply

    def large_draft(self, tool):
        response = self.response()
        response['artifact']['scenes'] = [{**response['artifact']['scenes'][0], 'scene_id': f's{i}',
            'action_beat': '完整动作' * 1200, 'dialogue_lines': [
                {'line_id': f'l{i}', 'slot_id': 'A', 'text': '你好。', 'delivery': 'spoken'}]} for i in range(35)]
        response['artifact']['script_doc']['highlights'] = ['亮点' * 2000, '最后亮点']
        with self.model(response):
            return tool.call('script_writer_a2a', writer_fixture.CREATE)

    def manifest(self, card):
        with db.tx() as cur:
            return db.decode(interactions._read(cur, self.cid, card['id'])['content'])['script_pages']

    @handoff('create ask_user edit get', edits=1, confirmed=False)
    def test_deleted_conversation_preserves_writer_versions_receipts_and_full_page_bytes(self):
        from api.studio import delete_conversation
        from scripts.storage_inventory import referenced
        from shared import conversation_deletion
        from shared.objects import digest
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('retained-writer-pages')
            draft = self.large_draft(tool)
            card = self.card(tool, draft)
            changed = tool.call('script_writer_a2a', {'action':'edit','task_id':draft['task_id'],
                'expected_revision':draft['revision'],'dialogue_edits':[{'line_id':'l34','text':'改稿后再见。'}]})
        self.assertEqual(changed['artifact_version'],2)
        page_ref = self.manifest(card)['object_ref']
        with db.tx() as cur:
            cur.execute('SELECT revision,state,input_ref,response_ref,result_ref,model_request_id '
                        'FROM scriptwriter_operations WHERE task_id=%s ORDER BY revision LIMIT 3',(draft['task_id'],))
            original = cur.fetchall()
            self.assertEqual(len(original),2)
            # Close the owned fixture seed; production completion is independently
            # tested by director lifecycle cases. Deletion itself uses the API.
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(self.tid,))
            cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL WHERE id=%s',(self.cid,))
        refs = [page_ref] + [db.decode(row[field]) for row in original
            for field in ('input_ref','response_ref','result_ref') if row[field]]
        expected = {self.store.key(ref):ref for ref in refs}
        self.assertGreaterEqual(len(expected),5)
        with referenced(batch_size=2,pause_ms=50) as inventory:
            for key in expected:self.assertIn(('default',key),inventory)
        self.assertEqual(delete_conversation(self.cid,self.uid)['status'],'deleting')
        # Resume with fresh transactions, including after a partial first batch.
        for _ in range(5):self.assertTrue(conversation_deletion.process_one())
        for _ in range(160):
            if not conversation_deletion.process_one():break
        else:self.fail('Owned deletion did not converge')
        with db.tx() as cur:
            cur.execute('SELECT deletion_state,next_seq FROM conversations WHERE id=%s',(self.cid,))
            parent = cur.fetchone()
            self.assertEqual(parent['deletion_state'],'deleted')
            cur.execute('SELECT revision,state,input_ref,response_ref,result_ref,model_request_id '
                        'FROM scriptwriter_operations WHERE task_id=%s AND is_deleted=1 ORDER BY revision LIMIT 3',(draft['task_id'],))
            self.assertEqual(cur.fetchall(),original)
            for table in ('scriptwriter_tasks','director_context_state','interaction_gates'):
                cur.execute('SELECT id FROM '+table+' WHERE conversation_id=%s AND is_deleted=0 LIMIT 1',(self.cid,))
                self.assertIsNone(cur.fetchone())
            cur.execute('SELECT state FROM director_model_requests WHERE request_id=%s AND is_deleted=1',
                        (original[0]['model_request_id'],))
            self.assertEqual(cur.fetchall(),[{'state':'completed'}])
        with referenced(batch_size=2,pause_ms=50) as inventory:
            for key,ref in expected.items():
                self.assertIn(('default',key),inventory)
                output = self.folder/'verify-retained-object'
                self.store.get(ref,output)
                self.assertEqual(digest(output),{key:ref[key] for key in ('sha256','size')})
        with self.assertRaises(db.LeaseLost):
            tool.call('script_writer_a2a',{'action':'get','task_id':draft['task_id']})
        with db.tx() as cur:
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(self.cid,))
            self.assertEqual(cur.fetchone()['next_seq'],parent['next_seq'])

    @handoff('create ask_user ask_user reply reply reply edit get', edits=1)
    def test_real_tool_freezes_full_pages_without_embedding_artifact_or_storage_identity(self):
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-pages')
            draft = self.large_draft(tool)
            card = self.card(tool, draft)
            self.assertEqual(self.card(tool, draft), card)
            self.assertNotIn('script_artifact', card)
            self.assertNotIn('script_line_keys', card)
            self.assertEqual(set(card['script_pages']), {'count'})
            self.assertLess(len(db.encode(card).encode()), 4096)
            manifest = self.manifest(card)
            from scripts.storage_inventory import reference_keys
            self.assertIn(('default', self.store.key(manifest['object_ref'])), reference_keys({'script_pages': manifest}))
            rows = []
            for index in range(card['script_pages']['count']):
                page = script_pages.read(manifest, index, store=self.store)
                rows.extend(page['rows'])
            self.assertEqual([(row['path'], row['value']) for row in rows],
                [(row['path'], row['value']) for row in script_pages.fields(draft['artifact'])])
            request = db.ident()
            with self.assertRaisesRegex(ValueError, '不属于'):
                self.reply(card, action='edit', edits={'dialogue_ops': [{'op': 'delete', 'line_id': 'not_original'}]})
            edits = {'dialogue_ops': [{'op': 'update', 'line_id': 'l34', 'text': '再见。'}],
                'highlight_edits': [{'index': 1, 'text': '修改最后亮点'}]}
            accepted = self.reply(card, action='edit', request_id=request, edits=edits)
            self.assertEqual(self.reply(card, action='edit', request_id=request, edits=edits), accepted)
            with db.tx() as cur:
                cur.execute('SELECT payload FROM turns WHERE id=%s', (accepted['turn_id'],))
                payload = db.decode(cur.fetchone()['payload'])
                self.assertEqual(payload['script_edits'], edits)
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                cur.execute("UPDATE turns SET status='running' WHERE id=%s", (accepted['turn_id'],))
                cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (accepted['turn_id'], self.cid))
            self.tid = accepted['turn_id']
            consumer = self.tool('writer-page-consumer')
            with self.model() as model:
                updated_card = consumer.interaction_edit(payload)
                model.assert_not_called()
            self.assertEqual(updated_card['script_version'], 2)
            changed = consumer.call('script_writer_a2a', {'action': 'get', 'task_id': draft['task_id']})
            self.assertEqual(changed['artifact']['scenes'][-1]['dialogue_lines'][0]['text'], '再见。')
            self.assertEqual(changed['artifact']['script_doc']['highlights'],
                [draft['artifact']['script_doc']['highlights'][0], '修改最后亮点'])

    @handoff('create ask_user reply')
    def test_http_owner_revision_range_capacity_corruption_and_history(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.interactions import router
        from api.main import http_failure
        from starlette.exceptions import HTTPException
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('writer-page-api'); draft = self.large_draft(tool); card = self.card(tool, draft)
        app = FastAPI(); app.include_router(router); app.add_exception_handler(HTTPException, http_failure)
        path = f'/api/conversations/{self.cid}/interactions/{card["id"]}/script-pages/'
        manifest = self.manifest(card)
        with TestClient(app) as client, patch('shared.script_pages.ObjectStore.attachments', return_value=self.store):
            # Real missing-credential path; the owner fixture below isolates the
            # route's SQL ownership guard from Redis/session infrastructure.
            self.assertEqual(client.get(path + '0?revision=1').status_code, 401)
            app.dependency_overrides[owner] = lambda: db.ident()
            self.assertEqual(client.get(path + '0?revision=1').status_code, 404)
            app.dependency_overrides[owner] = lambda: self.uid
            with patch('shared.script_pages.read', side_effect=AssertionError('invalid request reached object I/O')):
                self.assertEqual(client.get(path + '0?revision=2').status_code, 409)
                self.assertEqual(client.get(path + '-1?revision=1').status_code, 422)
                self.assertEqual(client.get(path + '999?revision=1').status_code, 422)
            with patch('shared.script_pages._slots', BoundedSemaphore(0)):
                response = client.get(path + '0?revision=1')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers['Retry-After'], '5')
            first = client.get(path + '0?revision=1')
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers['Cache-Control'], 'private, no-store')
            ref = manifest['object_ref']; original_path = self.store.local / self.store.key(ref)
            saved = original_path.read_bytes()
            # Corrupt a different page. Page zero must still read only its own
            # frozen range, then its own corruption must be detected.
            damaged = bytearray(saved); damaged[-1] ^= 1; original_path.write_bytes(damaged)
            self.assertEqual(client.get(path + '0?revision=1').status_code, 200)
            damaged[0] ^= 1; original_path.write_bytes(damaged)
            from shared import telemetry
            from v6_provider_deletion_hooks import visible_assert_logs
            with telemetry.bind(injection_point=self._testMethodName), visible_assert_logs(self) as logs:
                self.assertEqual(client.get(path + '0?revision=1').status_code, 503)
            events = [json.loads(row.getMessage()) for row in logs.records if row.levelname == 'ERROR']
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['error_code'], 'script_page_unavailable')
            self.assertEqual((events[0]['conversation_id'],events[0]['gate_id'],events[0]['revision'],
                              events[0]['page'],events[0]['status']),(self.cid,card['id'],1,0,503))
            original_path.write_bytes(saved)
            self.reply(card)
            self.assertEqual(client.get(path + '0?revision=1').status_code, 200)
            self.assertEqual(client.get(path + str(card['script_pages']['count'] - 1) + '?revision=1').status_code, 200)


if __name__ == '__main__': unittest.main()
