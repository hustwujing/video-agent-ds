"""Real disposable MySQL and multiprocess media-domain isolation checks.

Lease expiry is explicit fault injection. No paid supplier calls are made.
"""
from contextlib import ExitStack
import multiprocessing
import os
import unittest
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence

import check_v4_discovery_queue as fixtures
from shared import admission, db, media, media_queue
from shared.runtime_config import media_slots


from v6_research_hooks import OwnedRedis


class GenerationDomains(OwnedRedis, unittest.TestCase):
    def setUp(self):
        fixtures.DiscoveryQueue.setUp(self)
        os.environ.update(
            XIAOBAI_CLUSTER_IMAGE_GENERATION_CONCURRENCY='2',
            XIAOBAI_CLUSTER_GENERATION_CONCURRENCY='2',
        )

    def _callTestMethod(self, method):
        created, captured, shares = {}, [], {}
        with DirectToolEvidence(self._testMethodName,{'execution_id':self.name}) as evidence, ExitStack() as stack:
            original = self.job
            def enqueue(domain):
                jid = evidence.call('media_queue.enqueue',lambda:original(domain),
                                    lambda value:{'result_category':domain,'result_count':int(bool(value))})
                self.assertNotIn(jid,created)
                created[jid] = domain
                return jid
            def observe(role, row):
                if row:
                    self.assertEqual(created[row['id']],{'generation':'video','image_generation':'image'}[role])
                    captured.append((row['id'],row['lease']))
            def race():
                results = self.race()
                for role,row,error in results:
                    self.assertIsNone(error)
                    observe(role,row)
                return results
            self.claim_race = lambda:evidence.call('media.claim_processes',race,
                lambda rows:{'result_category':'joined','result_count':len(rows),'matched_count':len(captured)})
            claim, cancel = media.claim, media.cancel
            def acquire(role, *, admission):
                row = evidence.call('media.claim',lambda:claim(role,admission=admission),
                    lambda result:{'result_category':role,'matched_count':int(bool(result))})
                observe(role,row)
                return row
            def stop(cur,cid,jid):
                return evidence.call('media.cancel',lambda:cancel(cur,cid,jid),
                    lambda result:{'result_category':result,'result_count':int(jid in created)})
            def slots(role):
                value = evidence.call('runtime_config.media_slots',lambda:media_slots(role),
                    lambda result:{'result_category':role,'resource_count':sum(result)})
                shares[role] = value
                return value
            self.slots = slots
            stack.enter_context(patch.object(self,'job',enqueue))
            stack.enter_context(patch.object(media,'claim',acquire))
            stack.enter_context(patch.object(media,'cancel',stop))
            method()
            with db.tx() as cur:
                cur.execute('SELECT id,status,generation_domain,lease FROM media_jobs ORDER BY pk_id LIMIT 9')
                rows = list(cur.fetchall())
                cur.execute('SELECT pk_id FROM provider_attempts LIMIT 1')
                self.assertIsNone(cur.fetchone())
            def route():
                names = [call['name'] for call in evidence.calls]
                expected = {0:['runtime_config.media_slots']*2, 1:['media_queue.enqueue']+['media.claim']*3,
                    2:['media_queue.enqueue']*2+['media.cancel']*3+['media.claim']*2,
                    8:['media_queue.enqueue']*8+['media.claim_processes']+['media.claim']*2}
                self.assertEqual(names,expected[len(created)])
                return {'result_count':len(names)}
            def duplicates():
                self.assertEqual(len(captured),{0:0,1:2,2:1,8:6}[len(created)])
                self.assertEqual(len({token for _,token in captured}),len(captured))
                self.assertEqual(len({jid for jid,_ in captured}),{0:0,1:1,2:1,8:6}[len(created)])
                return {'submit_count':0,'result_count':len(captured)}
            def identity():
                self.assertEqual({r['id']:r['generation_domain'] for r in rows},created)
                if not created:
                    self.assertEqual(shares,{'image_generation':(0,2),'generation':(1,2)})
                for row in rows:
                    if row['status']=='running':
                        self.assertIn((row['id'],row['lease']),captured)
                return {'matched_count':len(rows)+len(shares)}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('no_duplicate_side_effects',duplicates)
            evidence.assertion('original_identity_preserved',identity)

    def cleanup(self):
        fixtures.DiscoveryQueue.cleanup(self)

    def complete(self, job):
        fixtures.DiscoveryQueue.complete(self, job)

    def job(self, domain):
        uid, cid, tid, jid = (db.ident() for _ in range(4))
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",
                        (uid, 'domain-' + uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) "
                        "VALUES(%s,%s,'domain isolation',%s,'{}')", (cid, uid, cid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) "
                        "VALUES(%s,%s,%s,%s,'user','{}','completed')", (tid, cid, uid, tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,"
                        "generation_domain,dedupe_key,payload,status,phase,created_at,queue_deadline) "
                        "VALUES(%s,%s,%s,%s,'','run_generation',%s,%s,'{}','queued','queued',"
                        "NOW(6),NOW(6)+INTERVAL 5 MINUTE)", (jid, cid, uid, tid, domain, jid))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s', (jid,))
            media_queue.enqueue(cur, cur.fetchone())
        return jid

    def test_independent_processes_claim_only_their_domain_with_global_caps(self):
        image_ids = {self.job('image') for _ in range(4)}
        video_ids = {self.job('video') for _ in range(4)}
        results = self.claim_race()
        for role, allowed in (('image_generation', image_ids), ('generation', video_ids)):
            jobs = [job for actual, job, _ in results if actual == role and job]
            self.assertEqual(len(jobs), 2)
            self.assertEqual(len({job['id'] for job in jobs}), 2)
            self.assertTrue({job['id'] for job in jobs} <= allowed)
            for job in jobs:
                self.complete(job)
            self.assertIsNotNone(media.claim(role, admission=True))
        self.assertTrue(admission.audit())

    def race(self):
        context = multiprocessing.get_context('spawn')
        roles = ('image_generation',) * 3 + ('generation',) * 3
        barrier, output = context.Barrier(len(roles)), context.Queue(maxsize=len(roles))
        children = [context.Process(target=fixtures.claim_process, args=(role, barrier, output))
                    for role in roles]
        try:
            for child in children:
                child.start()
            results = [output.get(timeout=25) for _ in children]
            for child in children:
                child.join(timeout=5)
                self.assertEqual(child.exitcode, 0)
            self.assertFalse([error for _, _, error in results if error])
        finally:
            for child in children:
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=5)
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5)
            output.close()
            output.join_thread()
        return results

    def test_domain_recovery_keeps_original_job_and_fences_old_lease(self):
        jid = self.job('image')
        original = media.claim('image_generation', admission=True)
        self.assertEqual(original['id'], jid)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (jid,))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s', (jid,))
        self.assertIsNone(media.claim('generation', admission=False))
        restored = media.claim('image_generation', admission=False)
        self.assertEqual(restored['id'], jid)
        self.assertNotEqual(restored['lease'], original['lease'])
        with self.assertRaises(db.LeaseLost):
            with db.tx() as cur:
                media.owned(cur, original, lock=True)
        self.complete(restored)
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM media_queue_usage WHERE category='image_generation'")
            self.assertEqual(cur.fetchone()['running_count'], 0)
        self.assertTrue(admission.audit())

    def test_domain_cancel_and_rollback_preserve_both_projections(self):
        image = self.job('image')
        video = self.job('video')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s', (image,))
            cid = cur.fetchone()['conversation_id']
        with self.assertRaisesRegex(RuntimeError, 'injected rollback'):
            with db.tx() as cur:
                self.assertEqual(media.cancel(cur, cid, image), 'cancelled')
                raise RuntimeError('injected rollback')
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur, cid, image), 'cancelled')
            self.assertEqual(media.cancel(cur, cid, image), 'cancelled')
            cur.execute("SELECT category,SUM(active_count) AS active_count FROM queue_admission_usage "
                        "WHERE owner_id LIKE '#%' AND category IN ('image_generation','generation') GROUP BY category LIMIT 2")
            self.assertEqual({row['category']: row['active_count'] for row in cur.fetchall()},
                             {'image_generation': 0, 'generation': 1})
        self.assertIsNone(media.claim('image_generation', admission=True))
        self.assertEqual(media.claim('generation', admission=True)['id'], video)
        self.assertTrue(admission.audit())

    def test_image_thread_shares_are_independent_and_can_be_zero(self):
        os.environ.update(
            XIAOBAI_MEDIA_WORKER_COUNT='3',
            XIAOBAI_CLUSTER_IMAGE_GENERATION_ADMISSION_SLOTS='2',
            XIAOBAI_CLUSTER_IMAGE_GENERATION_POLL_SLOTS='8',
            XIAOBAI_CLUSTER_GENERATION_ADMISSION_SLOTS='4',
            XIAOBAI_CLUSTER_GENERATION_POLL_SLOTS='8',
        )
        self.assertEqual(self.slots('image_generation'), (0, 2))
        self.assertEqual(self.slots('generation'), (1, 2))


if __name__ == '__main__':
    unittest.main(verbosity=2)
