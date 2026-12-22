"""Owned SQL + actual immutable-file helper; migration never invokes a model."""
import os
from pathlib import Path
import tempfile
import unittest
from todos_conversion_evidence import conversion
from unittest.mock import patch

import check_agent_settings as fixtures
from scripts.convert_storyboard_settings import Converter, preserved_columns
from shared import db, maintenance
from shared.objects import ObjectStore


class Conversion(unittest.TestCase):
    close_database = fixtures.AgentSettings.close_database

    def setUp(self):
        fixtures.AgentSettings.setUp(self)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix='storyboard-migration-', dir=fixtures.ROOT / '.data')))
        store = ObjectStore()
        store.local = self.folder / 'objects'
        self.converter = Converter(store, self.folder)

    def original(self, *, status='completed', result=True):
        task = db.ident()
        session = {'task_id': task, 'model': 'hy4-flash', 'revision': 1, 'artifact_version': 1,
                   'messages': [{'role': 'system', 'content': '原始提示词'}],
                   'status': status, 'artifact': {'script_shots': [{'prompt': '原始分镜'}]}}
        input_ref = self.converter.put({'session': {**session, 'revision': 0}, 'request': {'original': True}})
        result_ref = self.converter.put(session) if result else None
        response_ref = self.converter.put({'response': '原响应', 'task_id': task, 'model_request_id': db.ident()})
        with db.tx() as cur:
            cur.execute('INSERT INTO storyboard_tasks(task_id,conversation_id,status,revision,artifact_version,session_ref,request_count) '
                        'VALUES(%s,%s,%s,1,1,%s,1)',
                        (task, self.cid, status, db.encode(result_ref) if result_ref else None))
            cur.execute('INSERT INTO storyboard_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,action,state,'
                        'side_effect_state,model_request_id,input_ref,response_ref,result_ref) '
                        "VALUES(%s,1,%s,%s,%s,%s,'create',%s,%s,%s,%s,%s,%s)",
                        (task, self.cid, db.ident(), db.ident(), db.ident()*2, status,
                         'unknown' if status == 'unknown' else 'completed', db.ident(),
                         db.encode(input_ref), db.encode(response_ref), db.encode(result_ref) if result_ref else None))
        return task, session, input_ref, result_ref

    def rows(self, task):
        with db.tx() as cur:
            cur.execute('SELECT id,task_id,status,revision,session_ref,effective_settings FROM storyboard_tasks WHERE task_id=%s', (task,))
            row = cur.fetchone()
            cur.execute('SELECT id,task_id,revision,input_ref,result_ref FROM storyboard_operations WHERE task_id=%s ORDER BY revision LIMIT 17', (task,))
            return row, cur.fetchall()

    def facts(self, shape=None):
        snapshot = maintenance.data_fingerprints(columns=shape)
        snapshot.pop('database_maintenance', None)
        return snapshot

    @conversion(1,0)
    def test_facts_original_objects_and_prompt_retained_idempotently(self):
        with maintenance.offline(test_database=True):
            task, session, input_ref, result_ref = self.original()
            shape = preserved_columns(self.facts())
            before = self.facts(shape)
            self.assertEqual(self.converter.run()['converted'], 1)
            self.assertEqual(before, self.facts(shape))
            row, operations = self.rows(task)
            settings = db.decode(row['effective_settings'])
            self.assertEqual(settings['model'], 'hy4-flash')
            self.assertEqual(settings['migration_sources']['session_ref'], result_ref)
            self.assertEqual(settings['migration_sources']['operations'][0]['input_ref'], input_ref)
            updated = self.converter.get(db.decode(row['session_ref']))
            self.assertEqual(updated.pop('settings_hash'), settings['settings_hash'])
            self.assertEqual(updated, session)
            self.assertEqual(self.converter.get(result_ref), session)
            changed_input = self.converter.get(db.decode(operations[0]['input_ref']))
            changed_input['session'].pop('settings_hash')
            self.assertEqual(changed_input, self.converter.get(input_ref))
            complete = self.facts()
            self.assertEqual(self.converter.run()['converted'], 0)
            self.assertEqual(self.facts(), complete)

    @conversion(1)
    def test_unknown_request_uses_original_input_and_preserves_uncertainty(self):
        with maintenance.offline(test_database=True):
            task, _, _, _ = self.original(status='unknown', result=False)
            before = self.facts(preserved_columns(self.facts()))
            self.converter.run()
            self.assertEqual(before, self.facts(preserved_columns(self.facts())))
            row, _ = self.rows(task)
            self.assertEqual(row['status'], 'unknown')
            self.assertIsNone(row['session_ref'])
            self.assertEqual(db.decode(row['effective_settings'])['model'], 'hy4-flash')

    @conversion(None,1)
    def test_upload_failure_does_not_publish_partial_conversion_and_can_rerun(self):
        with maintenance.offline(test_database=True):
            self.original()
            before = self.facts()
            original = self.converter.put
            calls = []
            def fail(data):
                calls.append(True)
                if len(calls) == 2:raise OSError('injected immutable upload failure')
                return original(data)
            with patch.object(self.converter, 'put', side_effect=fail):
                with self.assertRaisesRegex(OSError, 'injected'):
                    self.converter.run()
            self.assertEqual(before, self.facts())
            self.assertEqual(self.converter.run()['converted'], 1)

    @conversion(None)
    def test_inconsistent_model_and_missing_evidence_fail_before_row_changes(self):
        with maintenance.offline(test_database=True):
            task, session, _, _ = self.original()
            wrong = self.converter.put({'session': {**session, 'model': 'hy4-pro'}})
            with db.tx() as cur:
                cur.execute('UPDATE storyboard_operations SET input_ref=%s WHERE task_id=%s', (db.encode(wrong), task))
            before = self.facts()
            with self.assertRaisesRegex(ValueError, 'identity is inconsistent'):
                self.converter.run()
            self.assertEqual(before, self.facts())
            row, operations = self.rows(task)
            with self.assertRaisesRegex(ValueError, 'no recoverable'):
                self.converter.task({**row, 'session_ref': None}, [])
            with self.assertRaisesRegex(ValueError, 'hard bound'):
                self.converter.task(row, operations * 17)

    @conversion(None)
    def test_maintenance_required_and_missing_operation_rolls_back(self):
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance'):
            self.converter.run()
        with maintenance.offline(test_database=True):
            task, _, _, _ = self.original()
            row, operations = self.rows(task)
            before = self.facts()
            operations[0]['revision'] = 2
            with self.assertRaisesRegex(ValueError, 'operation identity changed'):
                self.converter.task(row, operations)
            self.assertEqual(before, self.facts())


if __name__ == '__main__':unittest.main()
