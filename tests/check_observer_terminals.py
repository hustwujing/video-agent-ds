"""Owned real MySQL checks for bounded monitoring across out-of-order completion."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from check_real_machine_expansion import RealMySQL
from shared import db
from shared.settings import DATA
from shared.runtime_config import value


class ObserverTerminals(RealMySQL):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='observer-terminals-')
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name)/'snapshot.json'
        self.state = Path(self.directory.name)/'cursor.json'
        self.uid,self.cid,self.tid,_ = self.conversation()
        self.raw_turn(self.uid,self.cid,self.tid)
        # The suite shares one owned database. Drain prior test history through
        # real bounded pages before each case starts its own task transitions.
        for _ in range(10):
            snapshot=self.observe()
            if not snapshot.get('media_backlog') and not snapshot.get('turn_backlog'):break
        else:self.fail('Prior fixture history did not drain within the test bound')

    def observe(self):
        run = subprocess.run([sys.executable, 'scripts/observe_active_conversations.py',
                              '--output',str(self.output),'--state',str(self.state)],
                             capture_output=True,text=True,timeout=30,env=os.environ)
        self.assertEqual(run.returncode,0,run.stderr[-2000:])
        return json.loads(self.output.read_text())

    def finish(self,jid,*,archived=False):
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='failed',phase='done',finished_at=NOW(6),is_deleted=%s WHERE id=%s",(int(archived),jid))

    def test_older_media_completion_survives_restart_and_cursor_advance(self):
        older=self.raw_job(self.uid,self.cid,self.tid)
        newer=self.raw_job(self.uid,self.cid,self.tid)
        self.observe()
        self.finish(newer); self.assertEqual(self.observe()['new_failed_media'],1)
        self.finish(older); self.assertEqual(self.observe()['new_failed_media'],1)
        self.assertEqual(self.observe()['new_failed_media'],0)

    def test_archived_pending_media_terminal_remains_observable(self):
        jid=self.raw_job(self.uid,self.cid,self.tid)
        self.observe(); self.finish(jid,archived=True)
        self.assertEqual(self.observe()['new_failed_media'],1)
        self.assertEqual(self.observe()['new_failed_media'],0)

    def test_archived_unfinished_rows_leave_pending_without_fake_completion(self):
        jid=self.raw_job(self.uid,self.cid,self.tid)
        tid=db.ident();self.raw_turn(self.uid,self.cid,tid,status='queued')
        self.observe()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET is_deleted=1 WHERE id=%s',(jid,))
            cur.execute('UPDATE turns SET is_deleted=1 WHERE id=%s',(tid,))
        result=self.observe();state=json.loads(self.state.read_text())
        self.assertEqual((result['new_terminal_media'],result['new_terminal_turns']),(0,0))
        self.assertEqual((result['new_archived_unfinished_media'],result['new_archived_unfinished_turns']),(1,1))
        self.assertEqual(result['archived_unfinished']['turns'][0]['id'],tid)
        self.assertNotIn(jid,state['pending_media']);self.assertNotIn(tid,state['pending_turns'])
        again=self.observe()
        self.assertEqual((again['new_archived_unfinished_media'],again['new_archived_unfinished_turns']),(0,0))

    def test_director_failure_between_samples_is_reported_once(self):
        self.observe()
        for status in ('failed','interrupted'):
            tid=db.ident(); self.raw_turn(self.uid,self.cid,tid,status=status)
            self.assertEqual(self.observe().get('new_failed_turns'),1)
            self.assertEqual(self.observe().get('new_failed_turns'),0)

    def test_older_director_finishes_after_newer_terminal(self):
        tid=db.ident(); self.raw_turn(self.uid,self.cid,tid,status='running')
        self.observe()
        newer=db.ident(); self.raw_turn(self.uid,self.cid,newer,status='completed')
        self.observe()
        with db.tx() as cur:cur.execute("UPDATE turns SET status='failed' WHERE id=%s",(tid,))
        self.assertEqual(self.observe().get('new_failed_turns'),1)
        self.assertEqual(self.observe().get('new_failed_turns'),0)

    def test_backlog_pages_do_not_repeat_watched_terminal_ahead_of_cursor(self):
        self.observe()
        from shared.media_queue import CATEGORIES
        page=max(100,sum(value('QUEUE_'+category.upper()+'_LIMIT') for category in CATEGORIES)+1)
        for _ in range(page*2+1):
            jid=self.raw_job(self.uid,self.cid,self.tid); self.finish(jid)
        tail=self.raw_job(self.uid,self.cid,self.tid)
        archived=self.raw_job(self.uid,self.cid,self.tid)
        first=self.observe(); self.assertTrue(first['media_backlog'])
        self.finish(tail)
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET is_deleted=1 WHERE id=%s',(archived,))
        second=self.observe(); self.assertTrue(second['media_backlog'])
        third=self.observe(); self.assertFalse(third['media_backlog'])
        self.assertEqual(sum(row['new_failed_media'] for row in (first,second,third)),page*2+2)
        self.assertEqual(sum(row['new_archived_unfinished_media'] for row in (first,second,third)),1)
        self.assertEqual(self.observe()['new_failed_media'],0)


if __name__=='__main__':unittest.main(verbosity=2)
