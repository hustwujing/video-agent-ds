"""Disposable MySQL checks for settings authority, CAS and retained identities."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Barrier
import unittest
from todos_settings_evidence import settings_case
from unittest.mock import patch

import pymysql

from shared import agent_policy, agent_settings as settings, db, maintenance, conversation_deletion
from scripts import migrate_agent_settings as migration
from shared.errors import OperationError


ROOT = Path(__file__).resolve().parents[1]


class AgentSettings(unittest.TestCase):
    def setUp(self):
        self.database = 'xiaobai_claim_check_settings_' + db.ident()[:12]
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_DB_NAME': self.database, 'XIAOBAI_DB_USER': 'root',
            'XIAOBAI_DB_PASSWORD': os.environ['MYSQL_ROOT_PASSWORD'], 'XIAOBAI_REDIS_URL': '',
            'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': '',
            'XIAOBAI_STORYBOARD_MODEL': 'hy4-flash',
            'XIAOBAI_STORYBOARD_ALLOWED_MODELS': 'hy4-flash,hy4-pro',
            'XIAOBAI_USER_PROMPT_PROFILES_ENABLED': '1',
            'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '1',
            'XIAOBAI_AGENT_PROFILE_VERSION_LIMIT': '256',
        }))
        self.admin = pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST', '127.0.0.1'),
            port=int(os.getenv('XIAOBAI_DB_PORT', '13307')), user='root',
            password=os.environ['MYSQL_ROOT_PASSWORD'], autocommit=True,
            connect_timeout=5, read_timeout=30, write_timeout=30)
        self.created = False
        self.addCleanup(self.close_database)
        with self.admin.cursor() as cur:
            cur.execute('CREATE DATABASE `' + self.database + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created = True
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for file in ('shared/schema.sql', 'shared/material_schema.sql'):
                for sql in (ROOT / file).read_text().split(';'):
                    if sql.strip():
                        cur.execute(sql)
        self.owner, self.other, self.cid, self.other_cid = [db.ident() for _ in range(4)]
        with db.tx() as cur:
            cur.executemany('INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,%s)',
                [(owner, 'settings-' + owner, 'unused') for owner in (self.owner, self.other)])
            cur.executemany('INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,%s,%s)',
                [(cid, owner, 'settings test', cid) for cid, owner in
                 ((self.cid, self.owner), (self.other_cid, self.other))])

    def close_database(self):
        if self.created:
            with self.admin.cursor() as cur:
                cur.execute('DROP DATABASE `' + self.database + '`')
        self.admin.close()

    def profile(self, **kwargs):
        values = dict(name='编剧规则', body_ref=agent_policy.prompt_identity('保留用户的准确台词'),
                      request_id=db.ident())
        values.update(kwargs)
        return settings.save_profile(self.owner, 'storyboard', **values)

    def selection(self, **kwargs):
        values = dict(model='hy4-pro', profile=None, expected_revision=0, request_id=db.ident())
        values.update(kwargs)
        return settings.save_selection(self.owner, self.cid, 'storyboard', **values)

    def assert_code(self, code, fn):
        with self.assertRaises(OperationError) as caught:
            fn()
        self.assertEqual(caught.exception.failure.code, code)

    @settings_case(1)
    def test_owner_boundaries_and_explicit_global_admin(self):
        self.assert_code('agent_settings_conversation_missing', lambda:
            settings.save_selection(self.owner, self.other_cid, 'storyboard', model=None,
                profile=None, expected_revision=0, request_id=db.ident()))
        profile = self.profile()
        self.assert_code('agent_profile_not_found', lambda:
            settings.save_selection(self.other, self.other_cid, 'storyboard', model=None,
                profile={'profile_id': profile['profile_id'], 'version': 1},
                expected_revision=0, request_id=db.ident()))
        with patch.dict(os.environ, {'XIAOBAI_LIBRARY_DEFAULT_ADMIN': '1'}):
            self.assert_code('agent_settings_forbidden', lambda:
                settings.save_policy(self.owner, 'storyboard', default_model='hy4-flash',
                    allowed_models=['hy4-flash'], profile_name='default', prompt_ref=None,
                    expected_revision=0, request_id=db.ident()))
        with db.tx() as cur:
            self.assertEqual(settings.list_profiles(cur, self.other)['items'], [])

    @settings_case(2,1)
    def test_exact_receipts_survive_flags_and_reject_changed_payload(self):
        request = db.ident()
        first = self.selection(request_id=request)
        with patch.dict(os.environ, {'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '0'}):
            self.assertEqual(self.selection(request_id=request), first)
            self.assert_code('agent_model_overrides_disabled', lambda:
                self.selection(expected_revision=1))
        self.assert_code('agent_settings_request_conflict', lambda:
            self.selection(request_id=request, model='hy4-flash'))
        request = db.ident()
        original = self.profile(request_id=request)
        with patch.dict(os.environ, {'XIAOBAI_USER_PROMPT_PROFILES_ENABLED': '0'}):
            self.assertEqual(self.profile(request_id=request), original)
        with db.tx() as cur:
            cur.execute('SELECT revision FROM conversation_agent_settings WHERE conversation_id=%s', (self.cid,))
            self.assertEqual(cur.fetchone()['revision'], 1)

    @settings_case(1,1)
    def test_two_connections_cas_only_one_winner(self):
        barrier = Barrier(2)
        def mutate():
            barrier.wait(timeout=10)
            try:
                return self.selection()
            except OperationError as exc:
                return exc.failure.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(mutate) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn('agent_settings_revision_conflict', results)

    @settings_case(1)
    def test_duplicate_profile_requests_create_one_identity(self):
        barrier, request = Barrier(2), db.ident()
        def mutate():
            barrier.wait(timeout=10)
            return self.profile(request_id=request)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(mutate) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(results[0], results[1])
        with db.tx() as cur:
            self.assertEqual(len(settings.list_profiles(cur, self.owner)['items']), 1)

    @settings_case(4,1)
    def test_version_snapshot_archive_and_retained_quota(self):
        first = self.profile()
        reference = {'profile_id': first['profile_id'], 'version': 1}
        frozen = self.selection(profile=reference)
        second = self.profile(profile_id=first['profile_id'], expected_version=1,
            body_ref=agent_policy.prompt_identity('新的规则正文'))
        self.assertNotEqual(first['body_ref'], second['body_ref'])
        self.assertEqual(frozen['prompt_ref'], first['body_ref'])
        self.assert_code('agent_profile_version_conflict', lambda:
            settings.archive_profile(self.owner, first['profile_id'], expected_version=1, request_id=db.ident()))
        request = db.ident()
        archived = settings.archive_profile(self.owner, first['profile_id'], expected_version=2, request_id=request)
        self.assertEqual(settings.archive_profile(self.owner, first['profile_id'],
            expected_version=2, request_id=request), archived)
        with db.tx() as cur:
            self.assertEqual(settings.list_profiles(cur, self.owner)['items'], [])
            retained = settings.read_profile(cur, self.owner, 'storyboard', reference, archived=True)
            self.assertEqual(retained['body_ref'], frozen['prompt_ref'])
            self.assert_code('agent_profile_not_found', lambda:
                settings.read_profile(cur, self.owner, 'storyboard', reference))
        self.assert_code('agent_profile_version_conflict', lambda:
            self.profile(profile_id=first['profile_id'], expected_version=2))
        with patch.dict(os.environ, {'XIAOBAI_AGENT_PROFILE_VERSION_LIMIT': '2'}):
            self.assert_code('agent_profile_version_limit', self.profile)

    @settings_case(3)
    def test_keyset_pagination_is_bounded_and_owner_scoped(self):
        versions = [self.profile() for _ in range(3)]
        with db.tx() as cur:
            first = settings.list_profiles(cur, self.owner, limit=2)
            second = settings.list_profiles(cur, self.owner, after=first['next_cursor'], limit=2)
            self.assertEqual([row['profile_id'] for row in first['items'] + second['items']],
                             [row['profile_id'] for row in versions])
            self.assertIsNone(second['next_cursor'])
            self.assert_code('agent_settings_cursor_invalid', lambda:
                settings.list_profiles(cur, self.owner, limit=101))

    @settings_case(1)
    def test_policy_revision_and_account_deletion(self):
        params = dict(default_model='hy4-pro', allowed_models=['hy4-flash', 'hy4-pro'],
            profile_name='default', prompt_ref=None, expected_revision=0, request_id=db.ident())
        with patch.dict(os.environ, {'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': self.owner}):
            result = settings.save_policy(self.owner, 'storyboard', **params)
            self.assertEqual(settings.save_policy(self.owner, 'storyboard', **params), result)
            self.assert_code('agent_settings_revision_conflict', lambda:
                settings.save_policy(self.owner, 'storyboard', **dict(params, request_id=db.ident())))
        with db.tx() as cur:
            resolved = settings.resolve(cur, settings.parent(cur, self.owner, self.cid), 'storyboard')
            self.assertEqual(resolved['model'], 'hy4-pro')
            cur.execute('UPDATE accounts SET is_deleted=1 WHERE id=%s', (self.owner,))
        self.assert_code('agent_settings_forbidden', self.selection)

    @settings_case(1,1)
    def test_receipt_failure_rolls_back_entire_mutation(self):
        with patch.object(settings, '_receipt', side_effect=RuntimeError('test transaction abort')):
            with self.assertRaises(RuntimeError):
                self.selection()
        with db.tx() as cur:
            cur.execute('SELECT revision FROM conversation_agent_settings WHERE conversation_id=%s', (self.cid,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.selection()['selection_revision'], 1)

    @settings_case(2,1,migrations=3)
    def test_migration_rerun_preserves_existing_settings_and_rejects_drift(self):
        self.profile()
        self.selection()
        with maintenance.offline(test_database=True):
            before = maintenance.data_fingerprints()
            before.pop('database_maintenance', None)
            migration.apply()
            migration.apply()
            after = maintenance.data_fingerprints(
                columns={name: row['columns'] for name, row in before.items()},
                order_by={name: row['order'] for name, row in before.items()})
            self.assertEqual(before, after)
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                cur.execute('ALTER TABLE agent_settings_receipts DROP INDEX idx_agent_settings_receipt_page')
                cur.execute('DROP TABLE agent_prompt_profiles')
            with self.assertRaisesRegex(RuntimeError, 'no persistent DDL applied'):
                migration.apply()
            with db.tx() as cur:
                cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES '
                    'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s', ('agent_prompt_profiles',))
                self.assertIsNone(cur.fetchone())

    @settings_case(0,migrations=2)
    def test_first_install_seeds_exact_roles_and_requires_maintenance(self):
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance exclusion required'):
            migration.apply()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                for table in migration.TABLES:
                    cur.execute('DROP TABLE ' + table)
            migration.apply()
        with db.tx() as cur:
            cur.execute('SELECT role,revision FROM agent_model_policies ORDER BY role LIMIT 6')
            self.assertEqual({row['role']: row['revision'] for row in cur.fetchall()},
                {role: 0 for role in agent_policy.ROLES})

    @settings_case(2,1)
    def test_conversation_deletion_archives_settings_but_retains_personal_profile(self):
        self.profile()
        self.selection()
        with db.tx() as cur:
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s", (self.cid,))
            conversation_deletion.enqueue(cur, self.cid)
        for _ in range(80):
            if not conversation_deletion.process_one():
                break
        else:
            self.fail('Deletion did not converge within its bounded test budget')
        with db.tx() as cur:
            for table in ('conversation_agent_settings', 'agent_settings_receipts'):
                cur.execute('SELECT is_deleted FROM ' + table + ' WHERE conversation_id=%s LIMIT 2', (self.cid,))
                self.assertEqual(cur.fetchall(), [{'is_deleted': 1}])
            self.assertEqual(len(settings.list_profiles(cur, self.owner)['items']), 1)
        self.assert_code('agent_settings_conversation_missing', self.selection)


if __name__ == '__main__':
    unittest.main()
