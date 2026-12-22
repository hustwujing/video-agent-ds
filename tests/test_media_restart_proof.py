"""Owned SQL fixture, no systemd or paid calls. Commands and process identities are controlled."""
from copy import deepcopy
from types import SimpleNamespace
import os
import unittest
from unittest.mock import patch

import check_provider_deletion as fixture_module
from shared import db
import media_restart_proof as proof


class ReplacementCounters(unittest.TestCase):
    def test_restart_resets_historical_automatic_restarts_on_all_workers(self):
        old = {name: dict(MainPID=str(i), InvocationID=str(i)*32, NRestarts=count)
               for name, i, count in [('media', 1, '2'), ('media@2', 2, '0')]}
        new = {name: dict(MainPID=str(i), InvocationID=str(i)*32, NRestarts='0')
               for name, i in [('media', 3), ('media@2', 4)]}
        proof.check_replacement(old, new)
        for name in old:
            for field, invalid in [('NRestarts', '1'), ('NRestarts', '2'), ('NRestarts', ''),
                                   ('MainPID', old[name]['MainPID']), ('InvocationID', old[name]['InvocationID'])]:
                with self.subTest(worker=name, field=field, value=invalid):
                    with patch.dict(new[name], {field:invalid}), self.assertRaises(RuntimeError):
                        proof.check_replacement(old, new)
        with patch.dict(old['media'], NRestarts=''), self.assertRaises(RuntimeError):
            proof.check_replacement(old, new)


@unittest.skipUnless(os.getenv('MYSQL_ROOT_PASSWORD'), 'Requires owned disposable MySQL')
class RestartProof(unittest.TestCase):
    close_database = fixture_module.ProviderDeletion.close_database
    fixture = fixture_module.ProviderDeletion.fixture

    def setUp(self):
        fixture_module.ProviderDeletion.setUp(self)
        job, self.key = self.fixture(state='accepted', running=True)
        self.cid, self.jid = job['conversation_id'], job['id']
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET task_id='original' WHERE job_id=%s", (self.jid,))
            cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL WHERE id=%s", (self.jid,))
        self.journal, self.history = {}, []
        self.command = self.enterContext(patch.object(proof.process, 'run', return_value=SimpleNamespace(returncode=0)))
        self.before = {'media':{'MainPID':'12','InvocationID':'a'*32,'NRestarts':'0'}}
        self.after = {'media':{'MainPID':'13','InvocationID':'b'*32,'NRestarts':'0'}}
        self.observe = self.enterContext(patch.object(proof, 'snapshot', side_effect=[self.before,self.after]))

    def save(self):
        self.history.append(deepcopy(self.journal))

    def run_once(self):
        return proof.restart_once(self.cid, self.jid, self.journal, self.save)

    def test_before_after_snapshot_and_pending_receipt(self):
        self.assertEqual(self.run_once(), {'state':'accepted','task_id':'original','request_key':self.key})
        self.assertEqual(self.command.call_args.args[0], ['systemctl','restart','media'])
        self.assertNotIn('after', self.history[0]['restart_intent'])
        self.assertTrue(self.history[-1]['restart_intent']['pending_after_restart'])
        with self.assertRaisesRegex(RuntimeError,'repeat'):
            self.run_once()
        self.command.assert_called_once()

    def test_restart_preconditions_use_bounded_index_paths(self):
        from contextlib import contextmanager
        indexes = []
        with db.tx() as cur:
            class Observer:
                def execute(self, sql, args=()):
                    self_case.assertIn('LIMIT ', sql)
                    cur.execute('EXPLAIN ' + sql, args)
                    indexes.extend(row['key'] for row in cur.fetchall())
                    return cur.execute(sql, args)

                def __getattr__(self, name):
                    return getattr(cur, name)

            @contextmanager
            def observe():
                yield Observer()

            self_case = self
            with patch.object(db, 'tx', observe):
                proof.active_job(self.cid, self.jid, provider=True)
        self.assertEqual(indexes, ['ix_media_claim','uk_media_id','uk_provider_request'])

    def test_other_job_prevents_restart(self):
        self.fixture(state='accepted', running=True)
        with self.assertRaisesRegex(RuntimeError, 'Exclusive'):
            self.run_once()
        self.command.assert_not_called()

    def test_active_lease_and_completed_request_do_not_prove_waiting(self):
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET lease=%s WHERE id=%s", (db.ident(), self.jid))
        self.assertIsNone(proof.active_job(self.cid, self.jid, provider=True))
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='completed' WHERE job_id=%s", (self.jid,))
        with self.assertRaisesRegex(RuntimeError, 'still-pending'):
            self.run_once()
        self.command.assert_not_called()

    def test_receipt_changed_after_restart_never_replays(self):
        def replace(*args, **kwargs):
            with db.tx() as cur:
                cur.execute("UPDATE provider_attempts SET task_id='replacement' WHERE job_id=%s", (self.jid,))
            return SimpleNamespace(returncode=0)
        self.command.side_effect = replace
        with self.assertRaisesRegex(RuntimeError,'pending receipt'):
            self.run_once()
        with self.assertRaisesRegex(RuntimeError,'repeat'):
            self.run_once()
        self.command.assert_called_once()

    def test_same_process_or_automatic_restart_is_inconclusive(self):
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            proof.check_replacement(self.before, self.before)
        self.after['media']['NRestarts'] = '1'
        with self.assertRaisesRegex(RuntimeError, 'automatic'):
            self.run_once()

    def test_intent_write_failure_stops_before_command(self):
        with self.assertRaises(OSError):
            proof.restart_once(self.cid, self.jid, self.journal, self.fail_save)
        self.command.assert_not_called()

    def fail_save(self):
        raise OSError('test journal full')


if __name__ == '__main__':
    unittest.main()
