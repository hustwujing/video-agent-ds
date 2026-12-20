"""Real disposable SQL and Redis. No supplier, model or paid consent."""
import os
from types import SimpleNamespace
import unittest

import check_v4_interactions as fixtures
from generation_design_consent import review, finish_review
from shared import db, design_reviews
from v6_research_hooks import OwnedRedis


class DesignConsent(OwnedRedis, unittest.TestCase):
    cleanup = fixtures.Interactions.cleanup
    job = fixtures.Interactions.job

    def setUp(self):
        fixtures.Interactions.setUp(self)
        os.environ.update(XIAOBAI_REDIS_URL=self.redis_url, XIAOBAI_REDIS_PREFIX='stage:' + db.ident() + ':')
        cid, uid, tid, lease = fixtures.Interactions.actor(self)
        self.case = dict(cid=cid, uid=uid, tid=tid, lease=lease)
        jid, asset = db.ident(), db.ident()
        ref = dict(sha256='a' * 64, size=40)
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', ('real-material-' + uid[:12], uid))
            cur.execute("UPDATE conversations SET active_run='test_run',director_turn_id=%s WHERE id=%s", (tid, cid))
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) "
                        "VALUES(%s,%s,'a.png','image/png',%s)", (asset, cid, db.encode(ref)))
            design_reviews.sync(cur, cid, 'test_run', {'image_a': dict(content_hash='b' * 64, object_ref=ref,
                                media_type='image/png')}, source_job_id=jid, source_targets=['image_a'])
        job = dict(domain='image', state='completed', job_id=jid, budget_verified_completed=True,
                   selected=['image_a'], artifacts=[dict(id=asset)])
        self.saved = []
        self.flow = SimpleNamespace(case=self.case, name='image_then_video', report=dict(run_id='test_run', jobs=[job]))
        self.flow.save = lambda: self.saved.append(dict(self.flow.report['design_receipt']))

    def test_bound_approval_and_exact_director_input(self):
        review(self.flow, {})
        receipt = self.flow.report['design_receipt']
        self.assertNotIn('turn_id', self.saved[0])
        with db.tx() as cur:
            finish_review(cur, self.case, receipt)
            cur.execute('SELECT state,confirmation_turn_id FROM design_review_states WHERE conversation_id=%s LIMIT 2',
                        (self.case['cid'],))
            self.assertEqual(list(cur.fetchall()), [dict(state='confirmed', confirmation_turn_id=receipt['turn_id'])])
            cur.execute('SELECT status FROM turns WHERE id=%s', (receipt['turn_id'],))
            self.assertEqual(cur.fetchone()['status'], 'completed')
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1', (self.case['cid'],))
            self.assertIsNone(cur.fetchone())
        with self.assertRaises(RuntimeError):
            review(self.flow, {})

    def test_foreign_asset_or_replaced_workspace_never_confirms(self):
        with self.assertRaises(RuntimeError):
            review(self.flow, {'new': 1})
        del self.flow.report['design_receipt']
        with db.tx() as cur:
            cur.execute('UPDATE assets SET object_ref=%s WHERE conversation_id=%s',
                        (db.encode(dict(sha256='c' * 64, size=40)), self.case['cid']))
        with self.assertRaises(RuntimeError):
            review(self.flow, {})
        with db.tx() as cur:
            self.assertEqual(len(design_reviews.pending(cur, self.case['cid'], 'test_run')), 1)

    def test_replaced_job_and_lost_lease_do_not_authorize(self):
        self.flow.report['jobs'][0]['job_id'] = db.ident()
        with self.assertRaises(RuntimeError):
            review(self.flow, {})
        del self.flow.report['design_receipt']
        self.case['lease'] = db.ident()
        with self.assertRaises(db.LeaseLost):
            review(self.flow, {})
        with db.tx() as cur:
            self.assertEqual(len(design_reviews.pending(cur, self.case['cid'], 'test_run')), 1)
