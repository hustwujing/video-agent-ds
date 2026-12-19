"""Offline media payload conversion, preserving every original request fact."""
import os
import unittest
from todos_conversion_evidence import conversion

import check_director_model_lifecycle as fixtures
from scripts import convert_media_workspace as migration
from shared import db, maintenance, media, media_workspace
from v6_research_hooks import OwnedRedis


class MediaWorkspaceConversion(OwnedRedis, unittest.TestCase):
    def setUp(self):
        fixtures.DirectorModelLifecycle.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url,
                          XIAOBAI_REDIS_PREFIX='media-conversion-test:'+db.ident()+':')
    close_database = fixtures.DirectorModelLifecycle.close_database
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope

    def legacy(self):
        scope = self.scope()
        accepted = media.submit(*scope, 'image_search', None, {'query':'原始请求'})
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (accepted['job_id'],))
            payload = db.decode(cur.fetchone()['payload']);payload.pop('_workspace')
            cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s', (db.encode(payload), accepted['job_id']))
        return accepted['job_id'], scope, payload

    @conversion(None,1,0)
    def test_maintenance_required_and_repeat_preserves_every_original_fact(self):
        jid, scope, payload = self.legacy()
        with self.assertRaisesRegex(RuntimeError, 'Offline maintenance exclusion required'):migration.convert()
        with maintenance.offline(test_database=True):
            before = maintenance.data_fingerprints();before.pop('database_maintenance', None)
            columns = {table:[col for col in row['columns'] if not(table=='media_jobs' and col=='payload')]
                       for table, row in before.items()}
            order = {table:row['order'] for table, row in before.items()}
            facts = maintenance.data_fingerprints(columns=columns, order_by=order)
            self.assertEqual(migration.convert()['converted'], 1)
            self.assertEqual(migration.convert()['converted'], 0)
            self.assertEqual(facts, maintenance.data_fingerprints(columns=columns, order_by=order))
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (jid,))
            current = db.decode(cur.fetchone()['payload'])
        self.assertEqual(media_workspace.original(current.pop('_workspace'), jid, scope[0]), {})
        self.assertEqual(current, payload)

    @conversion(None)
    def test_started_legacy_job_blocks_before_any_queued_conversion(self):
        first, _, payload = self.legacy()
        second, _, _ = self.legacy()
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='running',started_at=NOW(6) WHERE id=%s", (second,))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError, 'Started legacy'):migration.convert()
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (first,))
            self.assertEqual(db.decode(cur.fetchone()['payload']), payload)

    @conversion(None)
    def test_even_archived_original_request_evidence_prevents_guessing_a_base(self):
        jid, scope, payload = self.legacy()
        with db.tx() as cur:
            cur.execute('INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,is_deleted) '
                        "VALUES(%s,%s,%s,%s,'responses','completed',20,1)", (scope[0], jid, 'a'*64, db.ident()))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError, 'Original research model evidence'):migration.convert()
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (jid,))
            self.assertEqual(db.decode(cur.fetchone()['payload']), payload)

    @conversion(0,None)
    def test_existing_scope_must_match_original_job_and_hash(self):
        scope = self.scope()
        accepted = media.submit(*scope, 'image_search', None, {'query':'已有基线'})
        with maintenance.offline(test_database=True):
            self.assertEqual(migration.convert()['converted'], 0)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET payload=JSON_SET(payload,'$._workspace.job_id',%s) WHERE id=%s", (db.ident(), accepted['job_id']))
        with maintenance.offline(test_database=True):
            with self.assertRaises(media_workspace.Conflict):migration.convert()

    @conversion(None)
    def test_queued_legacy_analysis_requires_drain_even_without_model_attempts(self):
        jid, _, _ = self.legacy()
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='reference_analyze' WHERE id=%s",(jid,))
        with maintenance.offline(test_database=True):
            with self.assertRaisesRegex(RuntimeError,'Legacy reference analysis must drain'):migration.convert()


if __name__ == '__main__':unittest.main()
