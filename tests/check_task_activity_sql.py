"""Activity snapshots survive polling, event replay, cancellation and history reload."""
import unittest
from shared import db,sandbox_agents
import check_distributed_handoffs as handoffs

class ActivitySQL(handoffs.DistributedHandoffs):
    def fixture(self):
        uid,cid,tid,jid,lease=[db.ident() for _ in range(5)]
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'activity-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'activity',%s)",(cid,uid,cid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')",(tid,cid,uid,tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until,created_at) VALUES(%s,%s,%s,%s,'','agent_edit',%s,'{}','running','await_sandbox',%s,NOW(6)+INTERVAL 1 HOUR,NOW(6))",(jid,cid,uid,tid,jid,lease))
            cur.execute('INSERT INTO sandbox_agent_jobs(job_id,conversation_id) VALUES(%s,%s)',(jid,cid))
        return {'id':jid,'conversation_id':cid,'turn_id':tid,'lease':lease},uid

    def event(self,sequence,**fields):return {'sequence':sequence,'revision':0,'kind':'activity','activity':{'operations':sequence,'responses':1,'current':{'id':'step','kind':'execute','elapsed_ms':100},'recent':[]},**fields}

    def test_activity_batch_coalesces_and_replay_does_not_duplicate(self):
        job,uid=self.fixture();events=[self.event(1),self.event(2),{'sequence':3,'revision':0,'kind':'stage','stage':'agent_checking'}]
        sandbox_agents.commit_events(job,events);sandbox_agents.commit_events(job,events)
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' ORDER BY seq",(job['conversation_id'],));rows=[db.decode(r['payload']) for r in cur.fetchall()]
            cur.execute('SELECT event_cursor FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['event_cursor'],3)
        self.assertEqual(len(rows),2);self.assertEqual(rows[0]['activity']['operations'],2);self.assertEqual(rows[-1]['stage'],'agent_checking')

    def test_latest_activity_snapshot_is_available_after_history_reload(self):
        from api.history import window
        job,uid=self.fixture();event=self.event(1)
        event['activity']['reports']=[{'id':1,'text':'正在核对素材尺寸。','elapsed_ms':2000,'reasoning':'PRIVATE'}]
        sandbox_agents.commit_events(job,[event])
        page=window(job['conversation_id'],uid,tail=True)
        activities=[e for e in page['events']+page['context'] if e['payload'].get('activity')]
        self.assertTrue(activities);self.assertEqual(activities[-1]['payload']['activity']['current']['kind'],'execute')
        self.assertEqual(activities[-1]['payload']['activity']['reports'][0]['text'],'正在核对素材尺寸。')
        self.assertNotIn('PRIVATE',db.encode([event['payload'] for event in activities]))

    def test_old_or_future_revision_cannot_publish_or_advance_cursor(self):
        job,_=self.fixture()
        with db.tx() as cur:cur.execute('UPDATE sandbox_agent_jobs SET execution_revision=1 WHERE job_id=%s',(job['id'],))
        for revision in (0,2,True):
            with self.assertRaises(ValueError):sandbox_agents.commit_events(job,[self.event(1,revision=revision)])
        with db.tx() as cur:
            cur.execute('SELECT event_cursor FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['event_cursor'],0)
        sandbox_agents.commit_events(job,[self.event(1,revision=1)])

    def test_cancellation_and_lost_lease_do_not_publish_activity(self):
        job,_=self.fixture()
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s',(job['id'],))
        sandbox_agents.commit_events(job,[self.event(1)])
        with db.tx() as cur:
            cur.execute('SELECT event_cursor FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['event_cursor'],0)
            cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',(db.ident(),job['id']))
        with self.assertRaises(db.LeaseLost):sandbox_agents.commit_events(job,[self.event(1)])


def load_tests(loader, tests, pattern):
    # Inherit database lifecycle helpers, not the parent's separate case suite.
    names = sorted(name for name, value in ActivitySQL.__dict__.items()
                   if name.startswith('test_') and callable(value))
    return unittest.TestSuite(ActivitySQL(name) for name in names)


if __name__ == '__main__':
    from request_case_capture import install
    install(ActivitySQL)
    unittest.main(verbosity=2)
