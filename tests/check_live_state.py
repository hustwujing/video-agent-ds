"""Exercise Redis activity caching, terminal delivery and SSE initial reads without model calls."""
import os
from unittest.mock import patch
from fastapi.testclient import TestClient
from api.main import app, event_page
from shared import accounts, db, live_state
from redis.exceptions import RedisError


def main():
    uid, cid, tid = db.ident(), db.ident(), db.ident()
    username, password = 'live-check-' + uid[:10], db.ident()
    uid = accounts.create(username, password)
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until) "
                        "VALUES (%s,%s,'live check',%s,%s,NOW(6)+INTERVAL 1 HOUR)", (cid, uid, cid, db.ident()))
        with patch.dict(os.environ, {'XIAOBAI_COOKIE_PATH': '/', 'XIAOBAI_SECURE_COOKIE': '0'}):
            with TestClient(app) as client:
                client.post('/api/login', json={'username': username, 'password': password}).raise_for_status()
                path = f'/api/conversations/{cid}'
                state = client.get(path + '/activity').raise_for_status().json()
                assert not state['running'] and not state['queued']
                with patch('shared.db.connect', side_effect=AssertionError('warm activity must not query MySQL')):
                    assert client.get(path + '/activity').raise_for_status().json() == state
                    with patch('shared.live_state.client', side_effect=RedisError('offline')):
                        assert client.get(path + '/activity').status_code == 503
                with db.tx() as cur:
                    db.enqueue(cur, cid, 'user:livecheck', 'user', {'text': 'test'})
                    cur.execute('SELECT id FROM turns WHERE conversation_id=%s', (cid,))
                    tid = cur.fetchone()['id']
                assert client.get(path + '/activity').json()['queued']
                with db.tx() as cur:
                    cur.execute("UPDATE turns SET status='running' WHERE id=%s", (tid,))
                    db.event(cur, cid, 'turn.started', {'source': 'user'}, tid)
                assert client.get(path + '/activity').json()['running']
                with db.tx() as cur:
                    cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (tid,))
                    db.event(cur, cid, 'assistant.message', {'text': 'delivered'}, tid)
                    db.event(cur, cid, 'turn.completed', {}, tid)
                terminal = client.get(path + '/activity').raise_for_status().json()
                assert not terminal['running'] and not terminal['queued']
                with patch('api.main.event_page', wraps=event_page) as reads:
                    response = client.get(path + '/events').raise_for_status()
                    assert 'delivered' in response.text and 'event: activity' in response.text
                    assert 'retry: 30000' in response.text and 'event: heartbeat' in response.text
                    assert reads.call_count == 1, reads.call_count
                history = client.get(path + '/history').raise_for_status().json()
                assert history['events'][-1]['seq'] == terminal['cursor']
                assert client.get(path + '/history?after=' + str(terminal['cursor'])).json()['events'] == []
                other = db.ident()
                with patch('api.main.live_owner', return_value=other):
                    # Direct cache owner validation is independent of HTTP dependencies.
                    try: live_state.activity(cid, other, lambda: None)
                    except PermissionError: pass
                    else: raise AssertionError('foreign account accessed cached state')
                old_token = client.cookies.get('xiaobai_session')
                client.post('/api/logout').raise_for_status()
                client.cookies.set('xiaobai_session', old_token)
                assert client.get(path + '/activity').status_code == 401
        print('PASS: zero-SQL warm activity, queued/running/terminal invalidation, replay cursor, single SSE initial read, ownership and logout')
    finally:
        with db.tx() as cur:
            cur.execute('DELETE FROM conversation_events WHERE conversation_id=%s', (cid,))
            cur.execute('DELETE FROM turns WHERE conversation_id=%s', (cid,))
            cur.execute('DELETE FROM conversations WHERE id=%s', (cid,))
            cur.execute('DELETE FROM login_sessions WHERE owner_id=%s', (uid,))
            cur.execute('DELETE FROM accounts WHERE id=%s', (uid,))
        redis = live_state.client()
        redis.delete(*(live_state.key(kind, cid) for kind in ('state','version','lock')))


if __name__ == '__main__':
    main()
