"""Actual Tools→media admission in disposable MySQL; no worker/cloud execution."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from check_real_machine_expansion import RealMySQL
from run_pagination_check import owned_redis
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, media, telemetry
from shared.task_contract import director_input
from tools import BY_NAME, SCHEMAS, Tools

POLICY = {'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
          'expected_errors': [
              {'code': 'invalid_input', 'phase': 'input_validation',
               'injection_point': 'sandbox_missing_artifacts', 'min_count': 2, 'max_count': 2,
               'expected_data': {'failed_attempt': 1, 'retry_limit': 2}},
              {'code': 'invalid_input', 'phase': 'input_validation',
               'injection_point': 'sandbox_empty_files', 'min_count': 1, 'max_count': 1,
               'expected_data': {'failed_attempt': 1, 'retry_limit': 2}},
              {'code': 'invalid_input', 'phase': 'input_validation',
               'injection_point': 'sandbox_text_files', 'min_count': 1, 'max_count': 1,
               'expected_data': {'failed_attempt': 1, 'retry_limit': 2}}]}


class SandboxSubmissionContract(RealMySQL):
    def test_explicit_delivery_contract_rejects_before_submission_and_preserves_updates(self):
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        with owned_redis(), tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder, \
             patch.dict(os.environ, {'XIAOBAI_DSH_TOOL_CORRECTION_RETRIES': '2',
                                    'XIAOBAI_SANDBOX_HARNESSES': 'deepseek',
                                    'XIAOBAI_SANDBOX_MODEL_DEEPSEEK': 'fixture'}), \
             DirectToolEvidence(self._testMethodName, {'conversation_id': cid, 'turn_id': tid}) as evidence:
            def tool():
                value = Tools({'id': cid, 'lease': lease}, {'id': tid}, Path(folder))
                value.request = {'sandbox_harness': 'deepseek'}
                return value
            base = {'title': 'owned delivery contract', 'instruction': 'Report the requested result', 'input_mode': 'none'}
            declaration = next(row for row in SCHEMAS if row['name'] == 'run_sandbox_task')
            self.assertIn('expected_artifacts', declaration['inputSchema']['required'])
            self.assertIs(declaration['inputSchema'], BY_NAME['run_sandbox_task'])
            self.assertNotIn('expected_artifacts', BY_NAME['update_sandbox_task']['required'])
            self.assertIn('text 传 []', director_input('original user input'))
            self.assertIn('files', declaration['inputSchema']['properties']['expected_artifacts']['description'])
            from runtime import director_policy
            from shared.task_inputs import describe
            from tools import validate
            required = ('title', 'instruction', 'input_mode', 'result_mode', 'expected_artifacts')
            self.assertEqual(declaration['inputSchema']['required'], list(required))
            self.assertEqual(list(declaration['inputSchema']['properties'])[:len(required)], list(required))
            for surface, prompt in (('tool', declaration['description']), ('system', director_policy()),
                                    ('resume', director_input('继续')), ('context', describe({}, {})['contract'])):
                with self.subTest(surface=surface):
                    self.assertIn('、'.join(required), prompt)
                    self.assertIn('任务标题', prompt)
                    self.assertIn('"result_mode":"files","expected_artifacts":["文件名.ext"]', prompt)
                    self.assertIn('text 传 []', prompt)
            self.assertEqual(BY_NAME['update_sandbox_task']['required'], ['job_id', 'instruction'])
            complete = {**base, 'result_mode': 'text', 'expected_artifacts': []}
            for field in required:
                with self.subTest(missing=field), self.assertRaisesRegex(ValueError, '缺少工具参数：' + field):
                    validate('run_sandbox_task', {k: v for k, v in complete.items() if k != field})
            queries_blocked = []
            for mode in ('text', 'files'):
                def missing(mode=mode):
                    # Missing required fields must not reach any SQL transaction.
                    with patch('shared.db.tx', side_effect=AssertionError('SQL reached before required field validation')) as tx, \
                         telemetry.bind(error_phase='input_validation', reason='sandbox_missing_artifacts', injection_point='sandbox_missing_artifacts'):
                        with self.assertRaisesRegex(ValueError, 'expected_artifacts'):
                            tool().call('run_sandbox_task', {**base, 'result_mode': mode})
                        queries_blocked.append(tx.call_count)
                        return tx.call_count
                evidence.call('run_sandbox_task', missing,
                              summarize=lambda count: {'result_category': 'required_field_rejected', 'submit_count': count},
                              injection_point='sandbox_missing_artifacts')
            for mode, names, point in [('files', [], 'sandbox_empty_files'), ('text', ['result.txt'], 'sandbox_text_files')]:
                def invalid(mode=mode, names=names, point=point):
                    with telemetry.bind(error_phase='input_validation', reason=point, injection_point=point):
                        with self.assertRaises(ValueError):
                            tool().call('run_sandbox_task', {**base, 'result_mode': mode, 'expected_artifacts': names})
                    with db.tx() as cur:
                        cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (cid,))
                        self.assertIsNone(cur.fetchone())
                    return 0
                evidence.call('run_sandbox_task', invalid,
                              summarize=lambda count: {'result_category': 'delivery_contract_rejected', 'submit_count': count},
                              injection_point=point)
            created = []
            for mode, names in [('text', []), ('files', ['result.txt'])]:
                result = evidence.call('run_sandbox_task',
                    lambda: tool().call('run_sandbox_task', {**base, 'result_mode': mode, 'expected_artifacts': names}),
                    summarize=lambda value: {'result_category': 'original_job_queued', 'submit_count': int(value['status'] == 'queued')})
                jid = result['job_id']; created.append(jid)
                with db.tx() as cur:
                    cur.execute('SELECT payload FROM media_jobs WHERE id=%s AND conversation_id=%s', (jid, cid))
                    payload = db.decode(cur.fetchone()['payload'])
                    self.assertEqual(payload['expected_artifacts'], names)
                    self.assertEqual(payload['result_mode'], mode)
                    cur.execute('SELECT job_id FROM sandbox_agent_jobs WHERE job_id=%s', (jid,))
                    self.assertEqual(cur.fetchone()['job_id'], jid)
                if mode == 'files':
                    update = evidence.call('update_sandbox_task',
                        lambda: tool().call('update_sandbox_task', {'job_id': jid, 'instruction': 'Keep original delivery; refine the text'}),
                        summarize=lambda value: {'result_category': 'original_job_updated', 'result_revision': value['revision']})
                    with db.tx() as cur:
                        cur.execute('SELECT payload FROM media_jobs WHERE id=%s AND conversation_id=%s', (jid, cid))
                        self.assertEqual(db.decode(cur.fetchone()['payload'])['expected_artifacts'], names)
                        cur.execute('SELECT payload FROM sandbox_agent_updates WHERE job_id=%s AND revision=%s', (jid, update['revision']))
                        updated = db.decode(cur.fetchone()['payload'])
                        self.assertNotIn('expected_artifacts', updated)
                def cancel():
                    with db.tx() as cur: return media.cancel(cur, cid, jid)
                self.assertEqual(evidence.call('cancel_queued_fixture', cancel,
                    summarize=lambda value: {'result_category': value, 'result_count': int(value == 'cancelled')}), 'cancelled')
            def verify():
                with db.tx() as cur:
                    cur.execute('SELECT id,status FROM media_jobs WHERE conversation_id=%s ORDER BY pk_id LIMIT 3', (cid,))
                    jobs = cur.fetchall()
                    cur.execute('SELECT id FROM sandbox_allocation_attempts WHERE job_id IN %s LIMIT 1', (tuple(created),))
                    allocation = cur.fetchone()
                    cur.execute('SELECT task_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (cid,))
                    provider = cur.fetchone()
                self.assertEqual([row['id'] for row in jobs], created)
                self.assertEqual([row['status'] for row in jobs], ['cancelled', 'cancelled'])
                self.assertEqual(queries_blocked, [0, 0]); self.assertIsNone(allocation); self.assertIsNone(provider)
                return {'submit_count': len(jobs), 'matched_count': len(set(created)), 'resource_count': int(bool(allocation or provider))}
            for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
                evidence.assertion(name, verify)


if __name__ == '__main__': unittest.main(verbosity=2)
