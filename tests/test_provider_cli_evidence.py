"""Offline evidence component checks; no SQL, provider, or new real-case ID."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from provider_cli_evidence import STREAM_LIMIT, save_cli_result


class ProviderCLIEvidence(unittest.TestCase):
    def test_exact_binary_streams_preserved_before_exit_assertion(self):
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, '-c',
                "import os;os.write(1,b'\\xffstdout\\n');os.write(2,b'owned error\\x00\\n');raise SystemExit(2)"],
                capture_output=True, timeout=5, check=False)
            evidence = save_cli_result(temp, job_id='a'*32, request_key='b'*64, attempt=1, result=result)
            with self.assertRaises(AssertionError):
                self.assertEqual(result.returncode, 1)
            receipt = json.loads(Path(evidence['receipt_path']).read_text())
            self.assertEqual(receipt['exit_code'], 2)
            for name in ('stdout', 'stderr'):
                path = Path(receipt['streams'][name]['path'])
                self.assertEqual(path.read_bytes(), getattr(result, name))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(receipt['streams'][name]['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertNotIn('owned error', json.dumps(evidence))

    def test_timeout_and_truncation_cannot_be_reported_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            error = subprocess.TimeoutExpired(['owned'], 8, output=b'x'*(STREAM_LIMIT+1), stderr=b'partial')
            evidence = save_cli_result(temp, job_id='a'*32, request_key='b'*64, attempt=1, timeout=error)
            receipt = json.loads(Path(evidence['receipt_path']).read_text())
            self.assertTrue(evidence['timed_out'])
            self.assertFalse(evidence['complete'])
            self.assertIsNone(receipt['exit_code'])
            self.assertEqual(Path(receipt['streams']['stdout']['path']).stat().st_size, STREAM_LIMIT)
            self.assertEqual(receipt['streams']['stdout']['bytes'], STREAM_LIMIT+1)

    def test_repeat_receipt_never_overwrites_and_invalid_identity_refuses(self):
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.CompletedProcess([], 1, b'original', b'')
            first = save_cli_result(temp, job_id='a'*32, request_key='b'*64, attempt=1, result=result)
            second = save_cli_result(temp, job_id='a'*32, request_key='c'*64, attempt=2, result=result)
            self.assertNotEqual(first['receipt_path'], second['receipt_path'])
            self.assertTrue(Path(first['receipt_path']).is_file())
            with self.assertRaises(ValueError):
                save_cli_result(temp, job_id='a'*32, request_key='b'*64, attempt=3, result=result)

    def test_foreign_or_symlink_directory_refuses(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as other:
            parent = Path(temp)/'provider-cli-evidence'
            parent.symlink_to(other)
            with self.assertRaises(ValueError):
                save_cli_result(temp, job_id='a'*32, request_key='b'*64, attempt=1,
                                result=subprocess.CompletedProcess([], 1, b'', b''))
            self.assertEqual(list(Path(other).iterdir()), [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
