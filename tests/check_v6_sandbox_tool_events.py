"""Owned SQL cursor/lease/rollback and post-commit telemetry; no remote calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import logging
from threading import Barrier
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
import check_task_activity_sql as fixture
from shared import db, sandbox_agents, telemetry
from v6_sandbox_hooks import sandbox_sql_evidence


class SandboxToolSQL(lab.RealMySQL):
    fixture = fixture.ActivitySQL.fixture

    def setUp(self):
        super().setUp()
        self.logs=[]
        sink=self.logs
        class Handler(logging.Handler):
            def emit(self,record):
                row=json.loads(record.getMessage())
                if row.get('execution_id') and row.get('event') in {'tool.start','tool.end','sandbox.tool_summary'}:sink.append(row)
        self.handler=Handler();telemetry.configure();telemetry.log.addHandler(self.handler)
        self.addCleanup(telemetry.log.removeHandler,self.handler)

    def owned(self, *, parent=None):
        if parent is None:
            job,_=self.fixture()
        else:
            # Compare two batch sizes under one actual conversation/input scope.
            job={**parent,'id':db.ident(),'lease':db.ident()}
            with db.tx() as cur:
                cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(parent['id'],))
                owner=cur.fetchone()['owner_id']
                cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until,created_at) "
                            "VALUES(%s,%s,%s,%s,'','agent_edit',%s,'{}','running','await_sandbox',%s,NOW(6)+INTERVAL 1 HOUR,NOW(6))",
                            (job['id'],job['conversation_id'],owner,job['turn_id'],job['id'],job['lease']))
                cur.execute('INSERT INTO sandbox_agent_jobs(job_id,conversation_id) VALUES(%s,%s)',(job['id'],job['conversation_id']))
        execution=db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_agent_jobs SET execution_id=%s,execution_revision=0 WHERE job_id=%s',(execution,job['id']))
        return job,execution

    def events(self,execution,count=1):
        return [{'sequence':index*2+offset,'revision':0,'execution_id':execution,
                 'kind':'tool.start' if offset==1 else 'tool.end','call_id':execution+':original-'+str(index),
                 'operation':'execute_python','outcome':'started' if offset==1 else 'completed',
                 **({} if offset==1 else {'exit_code':0}), 'ignored_code':'PRIVATE-CANARY'}
                for index in range(count) for offset in (1,2)]

    def cursor(self,job):
        with db.tx() as cur:
            cur.execute('SELECT event_cursor FROM sandbox_agent_jobs WHERE job_id=%s',(job['id'],))
            return cur.fetchone()['event_cursor']

    @sandbox_sql_evidence(calls=2,cursors=[2])
    def test_commit_emits_authoritative_identity_replay_once_without_contents(self):
        job,execution=self.owned();events=self.events(execution)
        with db.tx() as cur:
            cur.execute("EXPLAIN SELECT event_cursor,last_issue,execution_revision,execution_id FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0 FOR UPDATE",(job['id'],))
            plan=cur.fetchone();self.assertIn(plan['type'],('const','ref'));self.assertLessEqual(plan['rows'],1)
        spoofed={**job,'turn_id':db.ident()}
        sandbox_agents.commit_events(spoofed,events)
        sandbox_agents.commit_events(spoofed,events)
        self.assertEqual(self.cursor(job),2)
        self.assertEqual(len(self.logs),2)
        for row in self.logs:
            self.assertEqual(row['turn_id'],job['turn_id'])
            self.assertEqual(row['job_id'],job['id'])
            self.assertEqual(row['execution_id'],execution)
            self.assertEqual(row['execution_revision'],0)
            if row['event']=='tool.end':self.assertEqual(row['result_category'],'sandbox_tool_result')
        self.assertNotIn('PRIVATE',json.dumps(self.logs))

    @sandbox_sql_evidence(calls=4,cursors=[0])
    def test_sequence_revision_execution_and_lease_rollback_emit_nothing(self):
        job,execution=self.owned()
        for field,value in (('sequence',3),('revision',1),('execution_id',db.ident())):
            events=self.events(execution);events[-1][field]=value
            with self.assertRaises(ValueError):sandbox_agents.commit_events(job,events)
            self.assertEqual(self.cursor(job),0);self.assertEqual(self.logs,[])
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',(db.ident(),job['id']))
        with self.assertRaises(db.LeaseLost):sandbox_agents.commit_events(job,self.events(execution))
        self.assertEqual(self.logs,[])

    @sandbox_sql_evidence(calls=3,cursors=[8])
    def test_cancel_and_cross_connection_duplicate_do_not_publish_again(self):
        job,execution=self.owned();barrier=Barrier(2);events=self.events(execution,4)
        def concurrent():barrier.wait(timeout=5);sandbox_agents.commit_events(job,events)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(concurrent) for _ in range(2)]
            for future in futures:future.result(timeout=15)
        self.assertEqual(self.cursor(job),8);self.assertEqual(len(self.logs),8)
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s',(job['id'],))
        sandbox_agents.commit_events(job,[{**self.events(execution)[0],'sequence':9}])
        self.assertEqual(self.cursor(job),8);self.assertEqual(len(self.logs),8)

    @sandbox_sql_evidence(calls=2,cursors=[3])
    def test_summary_is_projected_once_with_same_execution_after_commit(self):
        job,execution=self.owned()
        summary={'sequence':3,'revision':0,'execution_id':execution,'kind':'sandbox.tool_summary',
                 'outcome':'completed','submit_count':1,'result_count':1,'failed_attempt':0,
                 'used':0,'total':0,'requested':0,'expected_count':1}
        events=self.events(execution)+[summary]
        sandbox_agents.commit_events(job,events);sandbox_agents.commit_events(job,events)
        self.assertEqual(self.cursor(job),3)
        self.assertEqual(len(self.logs),3)
        self.assertEqual(self.logs[-1]['event'],'sandbox.tool_summary')
        self.assertEqual(self.logs[-1]['execution_id'],execution)
        self.assertEqual(self.logs[-1]['submit_count'],1)

    @sandbox_sql_evidence(calls=2,cursors=[2,64])
    def test_tool_count_does_not_increase_sql_roundtrips(self):
        counts=[];real_tx=db.tx;parent=None
        for quantity in (1,32):
            job,execution=self.owned(parent=parent);parent=job;statements=[]
            @contextmanager
            def measured():
                with real_tx() as cur:
                    class Cursor:
                        def execute(self,sql,args=None):statements.append(sql);return cur.execute(sql,args)
                        def __getattr__(self,key):return getattr(cur,key)
                    yield Cursor()
            with patch.object(db,'tx',measured):sandbox_agents.commit_events(job,self.events(execution,quantity))
            counts.append(len(statements))
        self.assertEqual(counts,[4,4])


if __name__=='__main__':unittest.main(verbosity=2)
