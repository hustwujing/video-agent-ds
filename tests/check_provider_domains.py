"""Disposable MySQL provider budgets; controlled ledger writes, no paid calls."""
import multiprocessing
import os
import unittest

import check_v4_discovery_queue as fixtures
from shared import db


def reserve(domain, barrier, output):
    try:
        from shared.provider_capacity import blocked
        barrier.wait(timeout=15)
        with db.tx() as cur:
            result = blocked(cur, domain)
            if result is None:
                key = db.ident()
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id) "
                            "VALUES(%s,%s,%s,%s,%s)", (key, key, domain, key, key))
        output.put((domain, result, None))
    except Exception:
        import traceback
        output.put((domain, None, traceback.format_exc()[-3000:]))


class ProviderDomains(unittest.TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup

    def budgets(self, image=2, video=2, rate_image=2, rate_video=2):
        os.environ.update(XIAOBAI_PROVIDER_INFLIGHT_LIMIT=str(image+video),
                          XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT=str(image),
                          XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT=str(video),
                          XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE=str(rate_image+rate_video),
                          XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE=str(rate_image),
                          XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE=str(rate_video))

    def add(self, domain, state='unknown', archived=False, old=False):
        key = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,is_deleted) "
                        "VALUES(%s,%s,%s,%s,%s,%s,%s)", (key,key,domain,key,key,state,int(archived)))
            if old:
                cur.execute('UPDATE provider_attempts SET created_at=NOW(6)-INTERVAL 2 MINUTE WHERE job_id=%s', (key,))
        return key

    def test_multiprocess_global_and_domain_caps_are_atomic(self):
        self.budgets()
        context = multiprocessing.get_context('spawn')
        domains = ['image']*3 + ['video']*3
        barrier, output = context.Barrier(6), context.Queue(maxsize=6)
        children = [context.Process(target=reserve, args=(domain,barrier,output)) for domain in domains]
        try:
            for child in children: child.start()
            rows = [output.get(timeout=25) for _ in children]
            for child in children:
                child.join(timeout=5)
                self.assertEqual(child.exitcode,0)
            self.assertFalse([error for _,_,error in rows if error])
            self.assertEqual(sorted(domain for domain,result,_ in rows if result is None),
                             ['image','image','video','video'])
        finally:
            for child in children:
                if child.is_alive(): child.terminate(); child.join(timeout=5)
                if child.is_alive(): child.kill(); child.join(timeout=5)
            output.close(); output.join_thread()

    def test_archived_unknown_holds_domain_budget_but_not_other_domain(self):
        from shared.provider_capacity import blocked
        self.budgets(image=1,video=2)
        key=self.add('image',archived=True,old=True)
        with db.tx() as cur:
            self.assertEqual(blocked(cur,'image'),('domain_inflight',1,1))
            self.assertIsNone(blocked(cur,'video'))
            cur.execute('SELECT state,is_deleted FROM provider_attempts WHERE job_id=%s',(key,))
            self.assertEqual(cur.fetchone(),{'state':'unknown','is_deleted':1})

    def test_rate_archiving_zero_share_and_rollback(self):
        from shared.provider_capacity import blocked
        self.budgets(image=2,video=2,rate_image=1,rate_video=3)
        self.add('image',state='completed',archived=True)
        with db.tx() as cur:
            self.assertEqual(blocked(cur,'image'),('domain_submission_rate',1,1))
            self.assertIsNone(blocked(cur,'video'))
        self.budgets(image=0,video=4)
        with db.tx() as cur:
            self.assertEqual(blocked(cur,'image'),('domain_inflight',0,0))
        self.budgets()
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                self.assertIsNone(blocked(cur,'video'))
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id) "
                            "VALUES('rollback','rollback','video','rollback','rollback')")
                raise RuntimeError('rollback')
        with db.tx() as cur:
            self.assertIsNone(blocked(cur,'video'))
            cur.execute("SELECT pk_id FROM provider_attempts WHERE job_id='rollback' LIMIT 1")
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__':
    from background_case_capture import install
    install(ProviderDomains)
    unittest.main(verbosity=2)
