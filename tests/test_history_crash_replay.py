"""Exercise abrupt writer exit on either side of an owned MySQL event commit."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

from api import history
from shared import db
import check_real_machine_expansion as lab
from run_pagination_check import owned_redis


def write_failure(cid, tid, reference, point):
    if not os.environ.get('XIAOBAI_DB_NAME', '').startswith('xiaobai_claim_check_expand_historycrash_'):
        raise RuntimeError('Disposable history database required')
    from shared.errors import Failure
    failure = Failure('turn_interrupted', '处理进程中断', 'recovery', '请核对原任务', False, 'unknown')
    with db.tx() as cur:
        cur.execute("UPDATE turns SET status='interrupted' WHERE id=%s AND conversation_id=%s "
                    "AND is_deleted=0 AND status='running'", (tid, cid))
        if cur.rowcount != 1:
            raise AssertionError('Expected the original running turn')
        db.event(cur, cid, 'turn.failed', {'text': failure.message, 'error': failure.public(reference)}, tid)
        if point == 'before':
            os._exit(71)
    os._exit(72)


@unittest.skipUnless(os.getenv('MYSQL_ROOT_PASSWORD'), 'Disposable MySQL required')
class HistoryCrash(lab.RealMySQL):
    def test_replay_after_process_loss(self):
        self.enterContext(owned_redis())
        uid, cid, tid, _ = self.conversation()
        self.raw_turn(uid, cid, tid, 'running')
        with db.tx() as cur:
            db.event(cur, cid, 'turn.queued', {'source': 'user', 'text': 'fixture'}, tid)
        reference = db.ident()
        for point, expected in [('before', 71), ('after', 72)]:
            child = subprocess.run([sys.executable, str(Path(__file__).resolve()), cid, tid, reference, point],
                                   timeout=15, env={**os.environ, 'XIAOBAI_LIBRARY_SYNC_ENABLED': '0'})
            self.assertEqual(child.returncode, expected)
            page = history.window(cid, uid, tail=True)
            if point == 'before':
                self.assertEqual(page['cursor'], 1)
                self.assertEqual(page['events'][0]['payload']['_turn_status'], 'running')
        self.assertEqual(page['cursor'], 2)
        for replay in (history.window(cid, uid, after=1), history.window(cid, uid, before=3)):
            self.assertEqual(replay['events'][-1], page['events'][-1])
            self.assertEqual(sum(row['kind']=='turn.failed' for row in replay['events']), 1)
        event = page['events'][-1]
        self.assertEqual((event['turn_id'], event['payload']['_turn_status']), (tid, 'interrupted'))
        error = event['payload']['error']
        self.assertEqual((error['reference'], error['side_effect_state'], error['retryable']),
                         (reference, 'unknown', False))


if __name__ == '__main__':
    write_failure(*sys.argv[1:])
