"""Production category schedulers against disposable MySQL; controlled executors.

No supplier calls. Blocking is explicit fault injection; queue, leases,
transactions, cancellation and pool limits use the production implementations.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

import check_generation_domains as domains
import check_v4_discovery_queue as queues
from shared import admission, db, media


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import direct_dispatch
from direct_loop import DirectLoop


class MediaSchedulerSQL(unittest.TestCase):
    cleanup = queues.DiscoveryQueue.cleanup
    job = domains.GenerationDomains.job
    complete = queues.DiscoveryQueue.complete

    def setUp(self):
        queues.DiscoveryQueue.setUp(self)
        os.environ.update(XIAOBAI_MEDIA_WORKER_COUNT='2', XIAOBAI_MEDIA_CLAIM_SECONDS='0.1',
                          XIAOBAI_CLUSTER_IMAGE_GENERATION_CONCURRENCY='2',
                          XIAOBAI_CLUSTER_GENERATION_CONCURRENCY='2')
        for prefix in ('IMAGE_GENERATION', 'GENERATION', 'EDITING', 'DISCOVERY'):
            for suffix in ('ADMISSION_SLOTS', 'POLL_SLOTS'):
                os.environ['XIAOBAI_CLUSTER_' + prefix + '_' + suffix] = '2'
        spec = importlib.util.spec_from_file_location('actual_media_scheduler',
            Path(__file__).resolve().parents[1] / 'edit-worker/scheduler.py')
        self.scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.scheduler)
        self.stop = threading.Event()
        self.release = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.direct = self.enterContext(ExitStack())
        self.controlled = self.direct.enter_context(ThreadPoolExecutor(max_workers=4))
        self.loops = []
        self.seen = set()
        self.invoked = set()
        self.lock = threading.Lock()

        async def controlled(job, callback):
            self.assertEqual(job['kind'], 'run_generation')
            with self.lock:
                self.assertNotIn(job['id'], self.seen)
                self.seen.add(job['id'])
                self.invoked.add(asyncio.get_running_loop())
            # The controlled worker waits at test barriers and commits real SQL.
            await asyncio.get_running_loop().run_in_executor(self.controlled, callback, job)

        self.direct.enter_context(patch.object(direct_dispatch, 'execute', controlled))
        self.futures = []
        self.addCleanup(self.close_schedulers)

    def close_schedulers(self):
        self.stop.set()
        self.release.set()
        self.pool.shutdown(wait=True)
        for future in self.futures:
            future.result(timeout=5)

    def launch(self, role, execute):
        def other(job):
            self.assertNotEqual(job['kind'], 'run_generation')
            execute(job)

        loop = None
        if role in ('image_generation', 'generation'):
            # Two schedulers for the same category model two distinct workers.
            if not self.loops or any(role in roles for roles, _ in self.loops):
                self.loops.append((set(), self.direct.enter_context(DirectLoop(execute))))
            roles, loop = self.loops[-1]
            roles.add(role)
        self.futures.append(self.pool.submit(self.scheduler.run_category, role, self.stop, other, loop))

    def test_blocked_image_keeps_video_editing_and_discovery_moving(self):
        image_id = self.job('image')
        expected = {self.job('video'), queues.DiscoveryQueue.job(self, 'video_read'),
                    queues.DiscoveryQueue.job(self, 'image_search')}
        image_started, other_done = threading.Event(), threading.Event()
        completed, lock = set(), threading.Lock()

        def execute(job):
            if job['id'] == image_id:
                image_started.set()
                if not self.release.wait(timeout=15):
                    raise RuntimeError('Controlled image executor timeout')
            self.complete(job)
            with lock:
                completed.add(job['id'])
                if expected <= completed:
                    other_done.set()

        self.launch('image_generation', execute)
        self.assertTrue(image_started.wait(timeout=5))
        for role in ('generation', 'editing', 'discovery'):
            self.launch(role, execute)
        self.assertTrue(other_done.wait(timeout=8))
        self.assertNotIn(image_id, completed)
        self.close_schedulers()
        self.assertEqual(completed, expected | {image_id})
        self.assertEqual(len(self.invoked), 1)
        self.assertEqual(len(self.seen), 2)
        self.assertTrue(admission.audit())

    def test_waiting_original_image_recovers_without_new_admission_slot(self):
        jid = self.job('image')
        original = media.claim('image_generation', admission=True)
        self.assertEqual(original['id'], jid)
        media.pause(original, 0, 'await_provider')
        os.environ['XIAOBAI_CLUSTER_IMAGE_GENERATION_ADMISSION_SLOTS'] = '0'
        recovered = []
        done = threading.Event()

        def execute(job):
            recovered.append(job)
            self.complete(job)
            done.set()

        self.launch('image_generation', execute)
        self.assertTrue(done.wait(timeout=5))
        self.close_schedulers()
        self.assertEqual([job['id'] for job in recovered], [jid])
        self.assertNotEqual(recovered[0]['lease'], original['lease'])
        self.assertEqual(self.seen, {jid})
        self.assertTrue(admission.audit())

    def test_two_identical_schedulers_bound_claims_then_release_next_batch(self):
        ids = {self.job('image') for _ in range(5)}
        active, peak, completed = 0, 0, set()
        lock, full, done = threading.Lock(), threading.Event(), threading.Event()

        def execute(job):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    full.set()
            if not self.release.wait(timeout=15):
                raise RuntimeError('Controlled execution timeout')
            self.complete(job)
            with lock:
                active -= 1
                completed.add(job['id'])
                if completed == ids:
                    done.set()

        self.launch('image_generation', execute)
        self.launch('image_generation', execute)
        self.assertTrue(full.wait(timeout=5))
        with db.tx() as cur:
            cur.execute("SELECT id FROM media_jobs WHERE status='running' ORDER BY pk_id LIMIT 4")
            self.assertEqual(len(cur.fetchall()), 2)
        self.release.set()
        self.assertTrue(done.wait(timeout=8))
        self.close_schedulers()
        self.assertEqual(peak, 2)
        self.assertEqual(len(self.invoked), 2)
        self.assertEqual(self.seen, ids)
        self.assertTrue(admission.audit())

    def test_cancelled_queued_image_is_never_executed_by_either_scheduler(self):
        jid = self.job('image')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s', (jid,))
            self.assertEqual(media.cancel(cur, cur.fetchone()['conversation_id'], jid), 'cancelled')
        next_id = self.job('image')
        executed, done = [], threading.Event()

        def execute(job):
            executed.append(job['id'])
            self.complete(job)
            done.set()

        self.launch('image_generation', execute)
        self.launch('image_generation', execute)
        self.assertTrue(done.wait(timeout=5))
        self.close_schedulers()
        self.assertEqual(executed, [next_id])
        self.assertEqual(self.seen, {next_id})
        self.assertTrue(admission.audit())


if __name__ == '__main__':
    from request_case_capture import install
    install(MediaSchedulerSQL)
    unittest.main(verbosity=2)
