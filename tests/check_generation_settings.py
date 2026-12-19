"""Owned SQL plus provider substitute: frozen models, fresh admission and original recovery."""
import os
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from provider_outcome_evidence import provider_evidence
from shared import db, provider
from shared.errors import OperationError


class GenerationSettings(unittest.TestCase):
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def setUp(self):
        fixtures.ProviderDeletion.setUp(self)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_VIDEO_MODEL':'paiwo-v7',
            'XIAOBAI_VIDEO_ALLOWED_MODELS':'paiwo-v7,sed2', 'XIAOBAI_IMAGE_MODEL':'seedream-5.0-pro',
            'XIAOBAI_IMAGE_ALLOWED_MODELS':'seedream-5.0-pro'}))

    def command(self, model='paiwo-v7'):
        return ['updream', 'generate', 'video', '--model', model, '--idempotency-key', 'owned', '--wait']

    @provider_evidence(calls=4, submits=1, polls=2)
    def test_removed_model_blocks_fresh_call_but_original_receipt_is_still_read(self):
        job, _ = self.fixture(state=None, running=True)
        calls = []
        def runner(command):
            calls.append(command)
            return {'ok':True, 'data':{'task_id':'original-owned', 'status':'running'}}
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID':job['id'], 'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
            provider.submit_and_wait(self.command(), 'mountain-take', 'primary', runner)
            with db.tx() as cur:
                cur.execute("UPDATE agent_model_policies SET revision=1,default_model='sed2',allowed_models=%s WHERE role='video'",
                            (db.encode(['sed2']),))
            with self.assertRaises(OperationError) as removed:
                provider.submit_and_wait(self.command(), 'harbor-take', 'primary', runner)
            self.assertEqual(removed.exception.failure.code, 'generation_model_removed')
            with self.assertRaises(ValueError):
                provider.submit_and_wait(self.command('sed2'), 'harbor-take', 'primary', runner)
            reply = provider.submit_and_wait(self.command(), 'mountain-take', 'primary', runner)
            self.assertEqual(reply['error']['code'], 'PROVIDER_PENDING')
        self.assertEqual(sum('generate' in command for command in calls), 1)
        with db.tx() as cur:
            cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2', (job['id'],))
            self.assertEqual(cur.fetchall(), [{'task_id':'original-owned','state':'accepted'}])

    @provider_evidence(calls=2)
    def test_mutated_frozen_settings_and_missing_model_never_reach_provider(self):
        job, _ = self.fixture(state=None, running=True)
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID':job['id'], 'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
            with self.assertRaises(ValueError):
                provider.submit_and_wait(['updream','generate','video','--wait'], 'mountain-take', 'primary',
                                         lambda _:self.fail('missing model reached provider'))
            with db.tx() as cur:
                cur.execute("UPDATE media_jobs SET payload=JSON_SET(payload,'$._generation_settings.model','sed2') WHERE id=%s", (job['id'],))
            with self.assertRaises(ValueError):
                provider.submit_and_wait(self.command('sed2'), 'mountain-take', 'primary',
                                         lambda _:self.fail('mutated settings reached provider'))
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 1', (job['id'],))
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__':unittest.main()
