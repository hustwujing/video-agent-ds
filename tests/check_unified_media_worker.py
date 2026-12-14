"""Actual executor threads with controlled queue/worker fault injection.

This verifies local scheduling isolation, not supplier or SQL availability.
"""
import importlib.util
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class LocalIsolation(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('media_scheduler_under_test', ROOT / 'edit-worker/scheduler.py')
        self.scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.scheduler)
        self.stop = threading.Event()
        self.release = threading.Event()
        self.threads = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.release.set()
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    def launch(self, role, execute):
        thread = threading.Thread(target=self.scheduler.run_category, args=(role, self.stop, execute))
        thread.start()
        self.threads.append(thread)

    def test_blocked_image_execution_does_not_block_video_or_continuation(self):
        entered, video_done, recovered = (threading.Event() for _ in range(3))
        sent = set()
        lock = threading.Lock()

        def claim(role, admission):
            key = (role, admission)
            with lock:
                if key in sent:
                    return None
                sent.add(key)
            return {'id': role + str(admission), 'role': role, 'admission': admission}

        def execute(job):
            if job['role'] == 'image_generation' and job['admission']:
                entered.set()
                if not self.release.wait(timeout=5):
                    raise RuntimeError('Controlled image operation timed out')
            elif job['role'] == 'generation':
                video_done.set()
            else:
                recovered.set()

        with patch.object(self.scheduler.media, 'claim', side_effect=claim), \
                patch.object(self.scheduler, 'media_slots', return_value=(1, 1)), \
                patch.object(self.scheduler, 'Waiter', side_effect=lambda: LocalWaiter(self.stop)):
            self.launch('image_generation', execute)
            self.assertTrue(entered.wait(timeout=3))
            self.launch('generation', execute)
            self.assertTrue(video_done.wait(timeout=3))
            self.assertTrue(recovered.wait(timeout=3))
            self.cleanup()

    def test_blocked_queue_lookup_is_confined_to_its_category(self):
        entered, completed = threading.Event(), threading.Event()
        sent = False

        def claim(role, admission):
            nonlocal sent
            if role == 'discovery':
                entered.set()
                self.release.wait(timeout=5)
                return None
            if not sent:
                sent = True
                return {'id': 'controlled-edit'}
            return None

        with patch.object(self.scheduler.media, 'claim', side_effect=claim), \
                patch.object(self.scheduler, 'media_slots', return_value=(1, 1)), \
                patch.object(self.scheduler, 'Waiter', side_effect=lambda: LocalWaiter(self.stop)):
            self.launch('discovery', lambda _: None)
            self.assertTrue(entered.wait(timeout=3))
            self.launch('editing', lambda _: completed.set())
            self.assertTrue(completed.wait(timeout=3))
            self.cleanup()

    def test_zero_share_never_claims_and_stop_exits(self):
        with patch.object(self.scheduler.media, 'claim') as claim, \
                patch.object(self.scheduler, 'media_slots', return_value=(0, 0)), \
                patch.object(self.scheduler, 'Waiter', side_effect=lambda: LocalWaiter(self.stop)):
            self.launch('image_generation', lambda _: self.fail('Zero share executed a task'))
            time.sleep(0.05)
            self.cleanup()
            claim.assert_not_called()


class LocalWaiter:
    def __init__(self, stopping):
        self.stopping = stopping

    def wait(self):
        self.stopping.wait(0.01)
        return False

    def close(self):
        pass


if __name__ == '__main__':
    unittest.main(verbosity=2)
