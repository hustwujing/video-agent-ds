"""Opt-in BOSS control API regression. Disposable MySQL, mocked storage, no external traffic."""
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api import main, transfer
from shared import accounts, db


@unittest.skipUnless(os.getenv('TRANSFER_API_MYSQL') == '1', 'requires an owned ephemeral MySQL container')
class TransferAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from check_isolated_arrival import owned_mysql
        from check_real_machine_expansion import RealMySQL

        class Control(RealMySQL):
            pass

        cls.enterClassContext(patch.dict(os.environ, XIAOBAI_REDIS_URL=''))
        cls.enterClassContext(owned_mysql())
        Control.setUpClass()
        cls.addClassCleanup(Control.tearDownClass)
        cls.fixture = Control()

    def setUp(self):
        self.uid, self.cid, _, _ = self.fixture.conversation()
        self.path = '/api/conversations/' + self.cid + '/assets/'
        self.token = db.ident()
        with db.tx() as cur:
            accounts.create_session(cur, self.uid, self.token)
        self.enterContext(patch.object(main, 'request_gate', main.Gate()))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.client.cookies.set('xiaobai_session', self.token)
        self.boss = self.enterContext(patch.object(transfer, 'boss'))
        self.boss.PART_BYTES = 8388608
        self.boss.begin.side_effect = lambda obj,size,media: dict(
            object_id=obj, storage='bos', prefix='owned', media_type=media, size=size,
            target='internal-target', upload_id='internal-session' if size else '')
        self.boss.presign_all.side_effect = lambda t,ttl: (
            [dict(url='https://signed.invalid', part_number=1, size=t['size'], headers={})] if t['size'] else [])
        self.boss.status.return_value = []
        self.boss.complete.side_effect = self.complete

    @staticmethod
    def complete(ticket, media_type):
        return {key:ticket[key] for key in ('storage','prefix','object_id','size')} | {'etag':'"verified"'}

    def post(self, op, body, code=200):
        result = self.client.post(self.path + op, json=body)
        self.assertEqual(result.status_code, code, result.text)
        self.assertNotIn('internal-', result.text)
        if code < 300:
            self.assertIn('no-store', result.headers['cache-control'])
        return result.json()

    def prepare(self, size=12):
        result = self.post('prepare', {'name':'../test.png','size':size}, 201)
        self.assertEqual(set(result), {'id','expires_at','part_size','parts'})
        self.assertEqual(len(result['parts']), int(bool(size)))
        return {'id':result['id']}

    def publication(self):
        with db.tx() as cur:
            cur.execute('SELECT id,name,object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 LIMIT 2',
                        (self.cid,))
            assets = list(cur.fetchall())
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='asset.ready' AND is_deleted=0 LIMIT 2", (self.cid,))
            return assets, [db.decode(row['payload']) for row in cur.fetchall()]

    def test_concurrent_commit_recovers_single_asset_and_event(self):
        with patch.object(main.obs, 'debug_enabled', return_value=True), patch.object(main.obs, 'capture') as capture:
            body = self.prepare()
            self.assertEqual(self.post('status', body), dict(**body, received=[]))
            capture.assert_not_called()
        barrier = Barrier(2, timeout=5)

        def synchronize(ticket, media):
            barrier.wait()
            return self.complete(ticket, media)

        self.boss.complete.side_effect = synchronize
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _:self.post('commit', body, 201), range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.post('commit', body, 201), first)
        self.assertEqual(self.post('status', body), dict(**body, received=[1]))
        self.post('abort', body, 409)
        self.boss.abort.assert_not_called()
        self.assertEqual(self.boss.complete.call_count, 2)
        (asset,), (event,) = self.publication()
        self.assertEqual(first, dict(**body, name=asset['name']))
        self.assertNotIn('/', first['name'])
        self.assertIsInstance(event.pop('at'), int)
        self.assertEqual(event, dict(**first, media_type='image/png'))
        self.assertEqual(db.decode(asset['object_ref']), self.complete(*self.boss.complete.call_args.args))

    def test_zero_and_abort_are_idempotent(self):
        body = self.prepare(0)
        self.post('commit', body, 201)
        self.assertEqual(self.post('status', body), dict(**body, received=[]))
        body = self.prepare()
        for _ in range(2):
            self.assertEqual(self.post('abort', body), dict(**body, cancelled=True))
        self.assertEqual(self.boss.abort.call_args_list[0], self.boss.abort.call_args_list[1])
        self.post('commit', body, 410)
        self.post('status', body, 410)
        self.assertEqual(len(self.publication()[0]), 1)

    def test_abort_expiry_and_identity_drift_during_verification(self):
        for operation, code in [('abort',410),('expire',410),('change',409),('delete',404)]:
            body = self.prepare()

            def mutate(ticket, media):
                if operation == 'abort':
                    transfer._abort(self.cid, self.uid, transfer.Upload(**body))
                else:
                    with db.tx() as cur:
                        if operation == 'delete':
                            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (self.cid,))
                        elif operation == 'expire':
                            cur.execute('UPDATE asset_uploads SET expires_at=NOW(6) WHERE id=%s', (body['id'],))
                        else:
                            cur.execute("UPDATE asset_uploads SET name='modified' WHERE id=%s", (body['id'],))
                return self.complete(ticket, media)

            self.boss.complete.side_effect = mutate
            self.post('commit', body, code)
            self.assertEqual(self.publication(), ([], []))

    def test_api_denies_identity_injection_and_unauthorized_access(self):
        self.post('prepare', dict(name='x',size=True), 422)
        self.post('prepare', dict(name='x',size=0,object_id=db.ident()), 422)
        self.post('commit', dict(id=db.ident(),parts=[]), 422)
        foreign = self.fixture.conversation()[1]
        self.assertEqual(self.client.post(self.path.replace(self.cid,foreign)+'prepare',
                                         json=dict(name='x',size=1)).status_code, 404)
        self.client.cookies.clear()
        self.post('prepare', dict(name='x',size=1), 401)
        self.boss.begin.assert_not_called()
        self.boss.complete.assert_not_called()

    def test_slot_saturation_and_commit_rollback(self):
        with patch.object(transfer, '_SLOTS') as slots:
            slots.acquire.return_value = False
            self.post('prepare', dict(name='x',size=1), 503)
            self.boss.begin.assert_not_called()
        body = self.prepare()
        with patch.object(db, 'event', side_effect=RuntimeError('simulated interruption')):
            error = self.post('commit', body, 503)['error']
            self.assertEqual(error['code'], 'asset_publication_unknown')
            self.assertEqual(error['side_effect_state'], 'unknown')
            self.assertFalse(error['retryable'])
        self.assertEqual(self.publication(), ([], []))
        self.post('commit', body, 201)
        self.assertEqual(self.boss.complete.call_args_list[0], self.boss.complete.call_args_list[1])
        self.assertEqual(len(self.publication()[0]), 1)
