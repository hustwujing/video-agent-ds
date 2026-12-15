"""Provider task recovery must never adopt an unrelated request/trace UUID."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core.executor import _extract_task_id_from_error


class TaskIdentity(unittest.TestCase):
    def test_request_and_trace_identifiers_are_not_provider_tasks(self):
        identifier='12345678-1234-1234-1234-123456789abc'
        for label in ('request_id', 'trace_id', 'idempotency_key', '诊断编号'):
            with self.subTest(label=label):
                self.assertIsNone(_extract_task_id_from_error({'message':f'{label}={identifier}'}))

    def test_explicit_original_task_identity_is_preserved(self):
        identifier='12345678-1234-1234-1234-123456789abc'
        for error in ({'data':{'task_id':identifier}}, {'task_id':identifier},
                      {'message':f'等待任务 {identifier} 超时'}, {'message':f'task_id={identifier}'}):
            with self.subTest(error=error):
                self.assertEqual(_extract_task_id_from_error(error),identifier)
