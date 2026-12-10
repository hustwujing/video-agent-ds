"""Real MySQL equivalence/authorization checks, using only rolled-back fixtures.

No workers, model calls, or committed jobs. Run with the normal API DB config.
"""
from contextlib import contextmanager
import json
from unittest.mock import patch

from fastapi import HTTPException
import api.main as api
from api.auth import conversation
from api.conversation_reads import LATEST_MEDIA_SEQUENCE_SQL
from shared import db


LEGACY = """COALESCE((SELECT e.seq FROM conversation_events e
LEFT JOIN turns t ON t.id=e.turn_id AND t.conversation_id=c.id
WHERE e.conversation_id=c.id AND (e.kind IN ('job.completed','job.failed','job.cancelled')
OR (e.kind='assistant.message' AND t.source='media')) ORDER BY e.seq DESC LIMIT 1),0)"""


class Rollback(Exception):
    pass


def main():
    try:
        with db.tx() as cur:
            uid, other = db.ident(), db.ident()
            for ident in (uid, other):
                cur.execute("INSERT INTO accounts VALUES(%s,%s,'unused')", (ident, 'read-'+ident))
            ids = [db.ident() for _ in range(9)]
            expected = dict.fromkeys(ids[:8], 0)
            for i, cid in enumerate(ids):
                cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,created_at) "
                            "VALUES(%s,%s,'read regression',%s,'2026-01-01')", (cid, other if i==8 else uid, cid))
            media, user, foreign = (db.ident() for _ in range(3))
            for tid, cid, source in ((media,ids[4],'media'), (user,ids[4],'user'), (foreign,ids[8],'media')):
                cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,%s,'{}','completed',c.owner_id FROM conversations c WHERE c.id=%s", (tid,cid,tid,source,cid))

            def event(index, seq, kind, tid=None):
                cur.execute('INSERT INTO conversation_events VALUES(%s,%s,%s,%s,\'{}\')', (ids[index],seq,tid,kind))

            for i, kind in enumerate(('job.completed','job.failed','job.cancelled'), 1):
                event(i, 3, kind)  # NULL turn is allowed and must still count.
                event(i, 4, 'turn.progress')
                expected[ids[i]] = 3
            event(4, 4, 'assistant.message', media)
            event(4, 5, 'assistant.message', user)
            event(4, 6, 'assistant.message', foreign)  # Cross-conversation turn.
            event(4, 7, 'assistant.message', db.ident())  # Orphan turn.
            event(4, 8, 'assistant.message')
            expected[ids[4]] = 4
            event(5, 7, 'job.failed', db.ident())  # Orphan terminal still counts.
            expected[ids[5]] = 7
            cur.executemany('INSERT INTO conversation_events VALUES(%s,%s,NULL,\'turn.progress\',\'{}\')',
                            [(ids[6], seq) for seq in range(1,5001)])
            cur.executemany('INSERT INTO conversation_events VALUES(%s,%s,NULL,\'job.completed\',\'{}\')',
                            [(ids[7], seq) for seq in range(1,501)])
            expected[ids[7]] = 500
            event(8, 999, 'job.completed')

            # Raw history fixtures emulate rows preceding the stored cursor.
            cur.execute('UPDATE conversations c SET next_seq=COALESCE((SELECT MAX(e.seq)+1 FROM conversation_events e WHERE e.conversation_id=c.id),1) WHERE c.owner_id IN (%s,%s)',(uid,other))
            from shared.conversation_results import rebuild
            rebuild(cur,only_missing=False,conversation_ids=ids)

            for expression in (LEGACY, LATEST_MEDIA_SEQUENCE_SQL):
                cur.execute('SELECT c.id,'+expression+' AS media_seq FROM conversations c WHERE c.owner_id=%s', (uid,))
                assert {row['id']:row['media_seq'] for row in cur.fetchall()} == expected

            workspace = db.encode({'large.txt':{'content':'x' * 1048576}})
            cur.execute('UPDATE conversations SET workspace=%s,checkpoint=%s,next_seq=5001 WHERE id=%s',
                        (workspace, db.encode({'session':'x' * 524288}), ids[6]))
            full = conversation(cur, ids[6], uid)
            metadata = conversation(cur, ids[6], uid, full=False)
            assert metadata == {'id':ids[6], 'next_seq':5001}
            assert len(full['workspace']) > 1048576 and len(full['checkpoint']) > 524288
            for lock in (False, True):
                statements=[]
                class Capture:
                    def execute(self, sql, args):
                        statements.append(sql)
                        return cur.execute(sql, args)
                    def fetchone(self):
                        return cur.fetchone()
                assert conversation(Capture(),ids[6],uid,lock=lock,full=False) == metadata
                assert statements == ['SELECT id,next_seq FROM conversations WHERE id=%s AND owner_id=%s'+(' FOR UPDATE' if lock else '')]
                try:
                    conversation(cur,ids[6],other,lock=lock,full=False)
                except HTTPException as error:
                    assert error.status_code==404
                else:
                    raise AssertionError('foreign account authorized')

            @contextmanager
            def borrowed():
                yield cur

            with patch('shared.db.tx',borrowed):
                page=api.conversations(page=1,page_size=3,paged=True,uid=uid,cursor='')
                seen=[]
                while True:
                    seen.extend(row['id'] for row in page['items'])
                    assert all(row['media_seq']==expected[row['id']] for row in page['items'])
                    if not page['has_more']:
                        break
                    page=api.conversations(page=1,page_size=3,paged=True,uid=uid,cursor=page['next_cursor'])
                assert seen==sorted(expected,reverse=True)
                events=api.event_page(ids[6],uid,4998)
                assert [row['seq'] for row in events]==[4999,5000]
                with patch('shared.live_state.activity',side_effect=lambda cid,uid,load:load()):
                    state=api.activity_snapshot(ids[6],uid)
                    assert state=={'cursor':5000,'running':False,'queued':False}
                try:
                    api.event_page(ids[6],other,0)
                except HTTPException as error:
                    assert error.status_code==404
                else:
                    raise AssertionError('foreign history authorized')
            print('PASS: legacy/new SQL equivalent for empty, terminal, media/user/foreign/orphan turns, 5000 progress events, 500 terminal events; stable paged API, ownership, metadata-only row locks, event replay and cold activity; fixtures rolled back')
            print('Fixture full-row JSON bytes:',len(json.dumps(full,default=str)),
                  'metadata JSON bytes:',len(json.dumps(metadata)))
            raise Rollback()
    except Rollback:
        pass


if __name__=='__main__':
    main()
