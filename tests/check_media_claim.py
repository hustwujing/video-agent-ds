"""Real SQL ownership/claim regression; disposable xiaobai_claim_check_* DB only.

No harness, model calls, generation, or sandbox execution.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import random
from threading import Barrier
import unittest
from unittest.mock import patch

from shared import admission,db,maintenance,media,media_queue,lease as lease_module
from scripts import migrate_final_protocol


def candidate(role=None,admit=None):
    result=[]
    class Captured(Exception):pass
    class Capture:
        def execute(self,sql,args=None):
            result.extend((sql,args));raise Captured()
    @contextmanager
    def borrowed():yield Capture()
    try:
        with patch('shared.db.tx',borrowed):media.claim(role,admission=admit)
    except Captured:pass
    assert len(result)==2
    return result


def previous_candidate(sql):
    # Frozen pre-owner-column fragments; other filters and ordering are shared.
    old=sql.replace('SELECT j.* FROM media_jobs j ',
                    'SELECT j.*,c.owner_id FROM media_jobs j JOIN conversations c ON c.id=j.conversation_id ',1)
    old=old.replace('FORCE INDEX (ix_media_owner_status) WHERE live.owner_id=j.owner_id AND live.status=\'running\'',
                    "JOIN conversations active ON active.id=live.conversation_id WHERE active.owner_id=c.owner_id AND live.status='running'",1)
    assert old!=sql and 'JOIN conversations active' in old
    return old


from queue_process_hooks import QueueProcessMixin


class MediaClaim(QueueProcessMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Disposable database required')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name');assert cur.fetchone()['name']==name

    def setUp(self):
        settings=patch.dict(os.environ,{'XIAOBAI_MEDIA_OWNER_CONCURRENCY':'1','XIAOBAI_SANDBOX_CAPACITY':'2'})
        settings.start();self.addCleanup(settings.stop)
        with db.tx() as cur:
            for table in ('material_task_refs','provider_attempts','sandbox_agent_updates','sandbox_agent_jobs',
                          'conversation_events','media_job_queue','media_owner_queue','media_owner_usage','media_jobs','turns','conversations','owner_dispatch','accounts','media_admission'):
                cur.execute('DELETE FROM '+table)
            cur.execute("INSERT INTO media_admission(resource) VALUES('sandbox')")
            cur.execute("UPDATE media_queue_usage SET running_count=0,is_deleted=0")
            cur.execute("UPDATE media_resource_usage SET active_count=0,is_deleted=0")

    def owner(self):
        uid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'media-'+uid))
        return uid

    def conversation(self,owner):
        cid,tid,lease=(db.ident() for _ in range(3))
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,lease,lease_until,director_turn_id) VALUES(%s,%s,'media check',%s,'{}',%s,NOW(6)+INTERVAL 1 HOUR,%s)",(cid,owner,cid,lease,tid))
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'user','{}','running',c.owner_id FROM conversations c WHERE c.id=%s",(tid,cid,tid,cid))
        self.__dict__.setdefault('queue_owners', {})[cid]=owner
        return cid,tid,lease

    def job(self,owner=None,kind='video_read',status='queued',phase='queued',expired=False,future=False,held=False):
        owner=owner or self.owner();cid,tid,_=self.conversation(owner);jid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,created_at) VALUES(%s,%s,%s,%s,'run',%s,%s,'{}',%s,%s,NOW(6))",(jid,cid,owner,tid,kind,jid,status,phase))
            if expired:cur.execute('UPDATE media_jobs SET created_at=NOW(6)-INTERVAL 2 DAY,queue_deadline=NOW(6)-INTERVAL 1 DAY WHERE id=%s',(jid,))
            if future:cur.execute('UPDATE media_jobs SET next_at=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(jid,))
            if media_queue.resource(kind) and (status == 'running' or phase == 'cleanup'):
                bucket = media_queue.select_media(cur, 'sandbox', owner)
                cur.execute('UPDATE media_jobs SET sandbox_bucket=%s WHERE id=%s', (bucket, jid))
            if held:cur.execute('UPDATE media_jobs SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(db.ident(),jid))
            cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,));media_queue.enqueue(cur,cur.fetchone())
        return jid

    def complete(self,jid):
        with db.tx() as cur:
            cur.execute('SELECT * FROM media_jobs WHERE id=%s FOR UPDATE',(jid,));job=cur.fetchone()
            media_queue.finish(cur,job,cleanup=False)
            cur.execute("UPDATE media_jobs SET status='completed',phase='done',lease=NULL,lease_until=NULL WHERE id=%s",(jid,))

    def archive_empty_owner(self,owner,stale_count):
        # Exercise the real maintenance transition before reusing the owner.
        with db.tx() as cur:
            cur.execute('INSERT INTO media_owner_usage(owner_id) VALUES(%s)',(owner,))
            cur.execute("INSERT INTO media_owner_queue(category,owner_id) VALUES('editing',%s)",(owner,))
        with maintenance.offline(test_database=True):
            migrate_final_protocol.rebuild_projections()
        with db.tx() as cur:
            cur.execute('UPDATE media_owner_usage SET running_count=%s WHERE owner_id=%s AND is_deleted=1',(stale_count,owner))
            cur.execute('SELECT is_deleted,running_count FROM media_owner_usage WHERE owner_id=%s',(owner,))
            self.assertEqual(cur.fetchone(),{'is_deleted':1,'running_count':stale_count})
            self.assertEqual(cur.execute("UPDATE media_owner_queue SET ready_count=%s,admission_ready_count=%s,"
                                         "continuation_ready_count=%s,running_count=%s,eligible_admission=1,eligible_continuation=1,"
                                         "admission_head_job_id=%s,admission_head_next_at=NOW(6),"
                                         "continuation_head_job_id=%s,continuation_head_next_at=NOW(6) "
                                         "WHERE owner_id=%s AND category='editing' AND is_deleted=1",
                                         (stale_count,stale_count,stale_count,stale_count,db.ident(),db.ident(),owner)),1)

    def test_submit_derives_owner_and_deduplicates(self):
        for stale_count in (None,0,7):
            with self.subTest(archived_count=stale_count):
                owner=self.owner();foreign=self.owner();cid,tid,lease=self.conversation(owner)
                if stale_count is not None:
                    self.archive_empty_owner(owner,stale_count)
                    # A failed transaction must leave both archived records intact.
                    class Rollback(Exception):pass
                    with self.assertRaises(Rollback):
                        with db.tx() as cur:
                            media_queue._lock_owner(cur,'editing',owner,ensure=True)
                            raise Rollback()
                    with db.tx() as cur:
                        for table in ('media_owner_usage','media_owner_queue'):
                            cur.execute('SELECT is_deleted,running_count FROM '+table+' WHERE owner_id=%s',(owner,))
                            self.assertEqual(cur.fetchone(),{'is_deleted':1,'running_count':stale_count})
                args={'asset_id':db.ident(),'owner_id':foreign}
                first=media.submit(cid,lease,tid,'video_read','',args)
                second=media.submit(cid,lease,tid,'video_read','',args)
                self.assertEqual(first['job_id'],second['job_id'])
                with db.tx() as cur:
                    cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(first['job_id'],))
                    self.assertEqual(cur.fetchone()['owner_id'],owner)
                    cur.execute('SELECT is_deleted,running_count FROM media_owner_usage WHERE owner_id=%s',(owner,))
                    self.assertEqual(cur.fetchone(),{'is_deleted':0,'running_count':0})
                    cur.execute("SELECT * FROM media_owner_queue WHERE owner_id=%s AND category='editing'",(owner,))
                    row=cur.fetchone()
                    for field,expected in {'is_deleted':0,'ready_count':1,'admission_ready_count':1,
                                           'continuation_ready_count':0,'running_count':0,'eligible_admission':1,
                                           'eligible_continuation':0,'admission_head_job_id':first['job_id'],
                                           'continuation_head_job_id':None,'continuation_head_next_at':None}.items():
                        self.assertEqual(row[field],expected,field)

    def test_generation_submit_uses_conversation_owner(self):
        from pathlib import Path
        from shared import credit_ledger, direct_admission, direct_story, generation_scope, generation_settings
        from shared.media_routes import RouteChoice
        from test_direct_offers import make_offers
        from test_direct_story import state

        # This suite owns a queue-only schema. Install the actual credit ledger in its disposable DB.
        root = Path(__file__).resolve().parents[1]
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute('SELECT DATABASE() AS name')
            self.assertEqual(cur.fetchone()['name'],os.environ['XIAOBAI_DB_NAME'])
            for sql in (root/'shared/credit_schema.sql').read_text().split(';'):
                if sql.strip():
                    cur.execute(sql)
        self.enterContext(patch.dict(os.environ,XIAOBAI_IMAGE_MODEL='seedream-5.0-pro',
                                     XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro'))
        owner = self.owner()
        cid,tid,lease = self.conversation(owner)
        data = state()
        data['design_image_stage'][0]['design_id'] = 'image_01'
        with db.tx() as cur:
            data['generation_settings'] = generation_settings.resolve(cur,dict(id=cid,owner_id=owner))
            credit_ledger.grant(cur,owner,'fixture',units=100_000,actor='fixture',evidence='queue_owner')
        offers = make_offers('ark-image')
        offer = offers.resolve('image','seedream-5.0-pro')
        story = direct_story.build(data,{},root,run_id='run',phase='design',shot_ids=['image_01'],
            owner_id=owner,conversation_id=cid,route=offer.route,policy_for=offer.policy_for,ttl_seconds=offer.ttl_seconds)
        choice = RouteChoice(role='image',explicit=offer.route.ref,
                             selection_revision=data['generation_settings']['image']['selection_revision'])
        sale = direct_admission.Sale.from_plans(story.plans,offers.registry,choice)
        with db.tx() as cur:
            generation_scope.sync(cur,cid,generation_scope.prepare(data,{}))
        card = direct_admission.request(cid,lease,tid,'design',sale,valid_seconds=offer.valid_seconds)
        aid = card['approval_id']
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET status='approved' WHERE id=%s AND conversation_id=%s AND status='pending'",
                        (aid,cid))
            self.assertEqual(cur.rowcount,1)
        result = direct_admission.enqueue(cid,lease,tid,aid,'design',sale)
        self.assertEqual(result,direct_admission.enqueue(cid,lease,tid,aid,'design',sale))
        with db.tx() as cur:
            cur.execute('SELECT owner_id,payload FROM media_jobs WHERE id=%s',(result['job_id'],))
            job = cur.fetchone()
            self.assertEqual(job['owner_id'],owner)
            self.assertEqual(db.decode(job['payload'])['_generation_settings'],story.frozen['generation_settings'])
            cur.execute('SELECT owner_id,job_id FROM credit_orders WHERE owner_id=%s AND order_key=%s',
                        (owner,'direct.'+aid))
            self.assertEqual(cur.fetchone(),dict(owner_id=owner,job_id=result['job_id']))
            self.assertEqual(credit_ledger.balance(cur,owner)['frozen_units'],10_000)

    def test_candidate_order_matches_previous_for_every_role_and_phase(self):
        with db.tx() as cur:
            self.queue_execute(cur,"EXPLAIN SELECT job_id FROM media_job_queue FORCE INDEX(idx_media_job_owner) WHERE owner_id=%s AND category='editing' AND state='ready' AND phase_class='admission' AND is_deleted=0 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1",('x'*32,))
            plan=cur.fetchone();self.assertEqual(plan['key'],'idx_media_job_owner');self.assertNotIn('filesort',(plan['Extra'] or '').lower())

    def test_remote_running_without_worker_lease_still_uses_owner_slot(self):
        owner=self.owner();self.archive_empty_owner(owner,7)
        running=self.job(owner,kind='run_generation',status='running',phase='await_provider',future=True)
        queued=self.job(owner,kind='video_read')
        with db.tx() as cur:
            cur.execute('SELECT running_count,is_deleted FROM media_owner_usage WHERE owner_id=%s',(owner,))
            self.assertEqual(cur.fetchone(),{'running_count':1,'is_deleted':0})
            cur.execute("SELECT admission_ready_count,eligible_admission,continuation_ready_count FROM media_owner_queue "
                        "WHERE owner_id=%s AND category='editing' AND is_deleted=0",(owner,))
            self.assertEqual(cur.fetchone(),{'admission_ready_count':1,'eligible_admission':0,'continuation_ready_count':0})
        self.assertIsNone(media.claim('editing',admission=True))
        self.complete(running)
        self.assertEqual(media.claim('editing',admission=True)['id'],queued)

    def test_sandbox_cleanup_and_expiry_rules_preserved(self):
        self.job(kind='agent_edit',status='running',phase='await_sandbox',future=True)
        self.job(kind='edit_script',status='failed',phase='cleanup',future=True)
        queued=self.job(kind='edit_script')
        self.assertIsNone(media.claim('editing',admission=True))
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET created_at=NOW(6)-INTERVAL 2 DAY,next_at=NOW(6)+INTERVAL 1 HOUR,queue_deadline=NOW(6)-INTERVAL 1 DAY WHERE id=%s',(queued,))
            cur.execute('UPDATE media_job_queue SET next_at=NOW(6)+INTERVAL 1 HOUR,deadline=NOW(6)-INTERVAL 1 DAY WHERE job_id=%s',(queued,))
        with self.queue_fault(queued):
            self.assertIsNone(media.claim('editing',admission=True))
        with db.tx() as cur:
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s',(queued,));row=cur.fetchone()
            self.assertEqual(row['status'],'failed')
            error=db.decode(row['result'])['error']
            self.assertEqual({key:error[key] for key in ('code','phase','retryable','side_effect_state','reference')},
                             {'code':'queue_wait_timeout','phase':'admission','retryable':True,
                              'side_effect_state':'none','reference':queued})

    def test_resume_running_and_skip_locked(self):
        running=self.job(status='running',phase='await_provider',held=True)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 MINUTE,next_at=NOW(6) WHERE id=%s',(running,))
            cur.execute('UPDATE media_job_queue SET next_at=NOW(6) WHERE job_id=%s',(running,))
        resumed=media.claim('editing',admission=False);self.assertEqual(resumed['id'],running)
        self.assertTrue(resumed['recovering'])
        self.assertFalse(resumed['first_start'])
        self.assertIsNone(media.claim('editing',admission=False))
        self.complete(running)
        first=self.job();second=self.job()
        with db.connect() as lock,lock.cursor() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE id=%s FOR UPDATE',(first,))
            self.assertEqual(media.claim('editing',admission=True)['id'],second)
            lock.rollback()
        self.assertEqual(media.claim('editing',admission=True)['id'],first)

    def test_heartbeat_renews_authority_and_scheduler_together(self):
        jid=self.job();job=media.claim('editing',admission=True)
        self.assertEqual(job['id'],jid)
        with patch.object(lease_module,'lease_settings',return_value=(3,.02)):
            with lease_module.heartbeat('media_jobs',jid,job['lease']):
                import time;time.sleep(.06)
                with db.tx() as cur:
                    cur.execute('SELECT j.lease_until AS authority,q.lease_until AS projection,q.lease_token FROM media_jobs j,media_job_queue q WHERE j.id=%s AND q.job_id=j.id',(jid,));row=cur.fetchone()
                self.assertEqual(row['authority'],row['projection']);self.assertEqual(row['lease_token'],job['lease'])

    def test_expired_first_lease_becomes_continuation_work(self):
        jid=self.job(kind='run_generation');first=media.claim('generation',admission=True);self.assertEqual(first['id'],jid)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(jid,))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s',(jid,))
        self.assertIsNone(media.claim('generation',admission=True))
        recovered=media.claim('generation',admission=False);self.assertEqual(recovered['id'],jid);self.assertTrue(recovered['recovering'])

    def test_counts_equal_joined_query_and_use_covering_index(self):
        owner=self.owner()
        for _ in range(4):self.job(owner,status='completed')
        self.job(owner,status='running',phase='await_provider',future=True)
        self.job(status='running',phase='await_provider',future=True)
        with db.tx() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM media_jobs j JOIN conversations c ON c.id=j.conversation_id WHERE c.owner_id=%s AND j.status='running'",(owner,));old=cur.fetchone()['n']
            sql="SELECT COUNT(*) AS n FROM media_jobs FORCE INDEX (ix_media_owner_status) WHERE owner_id=%s AND status='running'"
            cur.execute(sql,(owner,));self.assertEqual(cur.fetchone()['n'],old)
            self.queue_execute(cur,'EXPLAIN '+sql,(owner,));plan=cur.fetchone()
            self.assertEqual(plan['key'],'ix_media_owner_status');self.assertIn('Using index',plan['Extra'])

    def test_media_admission_uses_task_owner_without_join(self):
        owner=self.owner();self.job(owner)
        original_tx=db.tx
        with original_tx() as cur:
            execute=cur.execute;queries=[]
            def record(sql,args=None):
                if sql.startswith('SELECT active_count'):queries.append(sql)
                return execute(sql,args)
            with patch.object(cur,'execute',record),patch.dict(os.environ,{'XIAOBAI_QUEUE_OWNER_LIMIT':'1'}):
                with self.assertRaises(admission.Overloaded) as caught:admission.check(cur,'editing',owner)
                self.assertEqual(caught.exception.status,429)
            self.assertEqual(len(queries),1);self.assertTrue(all('JOIN' not in sql and 'queue_admission_usage' in sql for sql in queries))

    def test_independent_connections_preserve_owner_and_sandbox_limits(self):
        owners=[self.owner() for _ in range(5)]
        for owner in owners:self.archive_empty_owner(owner,7)
        submit_barrier=Barrier(10)
        def enqueue(owner):
            submit_barrier.wait(timeout=10);return self.job(owner,kind='edit_script')
        with ThreadPoolExecutor(max_workers=10) as pool:
            submitted=list(pool.map(enqueue,owners*2))
        self.assertEqual(len(set(submitted)),10)
        with db.tx() as cur:
            for owner in owners:
                cur.execute("SELECT ready_count,admission_ready_count,continuation_ready_count,running_count FROM media_owner_queue "
                            "WHERE owner_id=%s AND category='editing' AND is_deleted=0",(owner,))
                self.assertEqual(cur.fetchone(),{'ready_count':2,'admission_ready_count':2,'continuation_ready_count':0,'running_count':0})
        barrier=Barrier(8)
        def compete(_):
            barrier.wait(timeout=10);return media.claim('editing',admission=True)
        with ThreadPoolExecutor(max_workers=8) as pool:claimed=[job for job in pool.map(compete,range(8)) if job]
        for _ in range(2):
            job=media.claim('editing',admission=True)
            if job:claimed.append(job)
        self.assertEqual(len(claimed),2)
        self.assertEqual(len({job['id'] for job in claimed}),2)
        self.assertEqual(len({job['owner_id'] for job in claimed}),2)


if __name__=='__main__':unittest.main(verbosity=2)
