"""No capacity means no random draw and no SQL dequeue attempt."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'dsh-worker'))
spec=importlib.util.spec_from_file_location('priority_director_main',ROOT/'dsh-worker/main.py')
main=importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)


class PriorityHarnessSlots(unittest.TestCase):
    def test_no_local_or_native_capacity_never_draws_or_claims(self):
        runtime=Mock()
        with patch.object(main.random,'randrange') as draw,patch.object(main.turns,'claim') as claim:
            self.assertIsNone(main.claim_available(runtime,4,4))
            self.assertIsNone(main.claim_available(runtime,0,0))
            runtime.available.return_value=False
            self.assertIsNone(main.claim_available(runtime,0,4))
            draw.assert_not_called();claim.assert_not_called()

    def test_available_slot_selects_class_using_same_configured_probability(self):
        runtime=Mock();runtime.available.return_value=True
        with patch.object(main.turns,'claim',return_value=('conversation','turn')) as claim:
            with patch.object(main.random,'randrange',return_value=0):
                self.assertEqual(main.claim_available(runtime,0,4),('conversation','turn'))
                self.assertTrue(claim.call_args.kwargs['priority_first'])
            with patch.object(main.random,'randrange',return_value=99):
                main.claim_available(runtime,0,4)
                self.assertFalse(claim.call_args.kwargs['priority_first'])

    def test_activity_ttl_covers_all_retry_and_poll_intervals(self):
        from shared.runtime_config import validate
        for name in ('QUEUE_RETRY_SECONDS','MEDIA_COLLECTION_RETRY_SECONDS','SANDBOX_CLEANUP_POLL_SECONDS'):
            with self.subTest(name=name),patch.dict('os.environ',{'XIAOBAI_'+name:'100','XIAOBAI_PRIORITY_ACTIVE_CACHE_SECONDS':'120'}):
                with self.assertRaisesRegex(ValueError,'Activity cache TTL'):
                    validate()

    def test_cancelled_priority_hint_read_releases_http_gate_without_sql(self):
        import httpx
        from api.main import app
        import api.main as api
        from shared.api_gate import Gate
        async def check():
            gate=Gate()
            with patch.object(api,'request_gate',gate),patch('shared.priority_cache.candidate',side_effect=asyncio.CancelledError),\
                    patch('shared.db.connect',side_effect=AssertionError('cache hint reached SQL')):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                    try:
                        await client.post('/api/conversations/'+'a'*32+'/messages',json={'text':'test','request_id':'cancel-hint'})
                    except (asyncio.CancelledError,RuntimeError):
                        pass
                self.assertEqual(gate.inflight,0)
                self.assertEqual(gate.ordinary,0)
        asyncio.run(check())


if __name__=='__main__':unittest.main()
