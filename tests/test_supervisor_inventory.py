"""Local supervisor crash recovery, no external requests."""
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from scripts import service_runner as runner


class Inventory(unittest.TestCase):
    def test_actual_kill_and_guarded_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            role = 'media-worker'
            process = subprocess.Popen([sys.executable, runner.__file__, sys.executable, '-c', 'import time;time.sleep(20)'],
                env={**os.environ, 'XIAOBAI_SERVICE':role, 'XIAOBAI_DATA':folder}, start_new_session=True)
            runtime = root / 'runtime'
            record = runtime / f'{role}-{process.pid}.json'
            try:
                deadline = time.monotonic() + 5
                while not record.exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                row = json.loads(record.read_text())
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            self.assertEqual(process.returncode, -9)
            deadline = time.monotonic() + 5
            while not runner.exited(row['pid']):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            current = runtime / f'{role}-{os.getpid()}.json'
            def publish():
                runner.publish_inventory(runtime, role, current, os.getpid(), logging.getLogger('test'))
            for change in (dict(scope='foreign'), dict(pid=os.getpid()), dict(unit='api'), dict(pid=-1)):
                record.write_text(json.dumps(row | change))
                publish()
                self.assertTrue(record.exists())
            record.write_text(json.dumps(row))
            publish()
            self.assertFalse(record.exists())
            self.assertEqual(json.loads(current.read_text())['pid'], os.getpid())
