"""Real isolated SQL quotas with controlled identity/activity and API rejection logs."""
from unittest.mock import patch
import unittest

from fastapi.testclient import TestClient
from check_real_machine_expansion import RealMySQL
from shared import db, sse_limit
from shared.api_gate import Gate


class SSERejections(RealMySQL):
    def rejected_request(self, limiter, owner_id, cid, reason, status):
        from api.main import app
        from api.auth import owner
        app.dependency_overrides[owner] = lambda: owner_id
        client = TestClient(app)  # No service lifespan: this fixture exercises rejection only.
        try:
            with patch('api.main.request_gate', Gate()), patch('api.main.sse_limiter', limiter), patch('api.main.activity_snapshot',
                    return_value={'running': True, 'queued': False, 'cursor': 0}), \
                    patch('api.observability.obs.event') as events:
                response = client.get('/api/conversations/' + cid + '/events')
                self.assertEqual(response.status_code, status)
                self.assertGreater(int(response.headers['Retry-After']), 0)
                records = [call.kwargs for call in events.call_args_list
                           if call.args and call.args[0] == 'http.server.end']
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]['sse_rejection_reason'], reason)
                if reason != 'local':
                    self.assertEqual(records[0]['conversation_id'], cid)
                self.assertIn('稍后重试', response.json()['detail'])
                error = response.json()['error']
                self.assertEqual(error['code'], f'sse_{reason}_capacity')
                self.assertEqual(error['phase'], 'admission')
                self.assertEqual(records[0]['error_code'], error['code'])
                self.assertTrue(error['retryable'])
        finally:
            client.close()
            app.dependency_overrides.pop(owner, None)

    def test_two_conversation_streams_span_instances_and_third_waits_until_release(self):
        uid, cid, _, _ = self.conversation()
        a = sse_limit.Limiter(cluster=4, owner=4, conversation=2, local=4)
        b = sse_limit.Limiter(cluster=4, owner=4, conversation=2, local=4)
        leases = []
        try:
            leases.extend((a.acquire(uid, cid), b.acquire(uid, cid)))
            self.rejected_request(b, uid, cid, 'conversation', 429)
            leases[0].close()
            leases.append(b.acquire(uid, cid))
            leases[0].close()
            self.assertTrue(leases[-1].valid())
            self.rejected_request(a, uid, cid, 'conversation', 429)
        finally:
            for lease in leases: lease.close()

    def test_owner_total_stays_two_across_conversations(self):
        uid, cid, _, _ = self.conversation()
        limiter = sse_limit.Limiter(cluster=4, owner=2, conversation=2, local=4)
        leases = []
        try:
            leases.extend((limiter.acquire(uid, cid), limiter.acquire(uid, db.ident())))
            self.rejected_request(limiter, uid, db.ident(), 'owner', 429)
            leases[0].close()
            leases.append(limiter.acquire(uid, db.ident()))
        finally:
            for lease in leases: lease.close()

    def test_cluster_and_local_rejections_report_distinct_causes(self):
        uid, cid, _, _ = self.conversation()
        a = sse_limit.Limiter(cluster=2, owner=4, conversation=2, local=2)
        b = sse_limit.Limiter(cluster=2, owner=4, conversation=2, local=2)
        leases = []
        try:
            leases.extend((a.acquire(uid, cid), a.acquire(uid, cid)))
            self.rejected_request(b, db.ident(), db.ident(), 'cluster', 503)
            self.rejected_request(a, db.ident(), db.ident(), 'local', 503)
        finally:
            for lease in leases: lease.close()


if __name__ == '__main__': unittest.main(verbosity=2)
