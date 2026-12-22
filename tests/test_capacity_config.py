import unittest
from unittest.mock import patch

from shared.runtime_config import share, media_slots, validate
from scripts.render_ingress import render


class CapacityConfigTests(unittest.TestCase):
    def test_single_model_deadlines_and_sandbox_envelope(self):
        from shared.runtime_config import value

        with patch.dict('os.environ', {}, clear=True):
            for key in ('GATEWAY_TOTAL_SECONDS', 'GATEWAY_READ_SECONDS', 'DSH_PROXY_TOTAL_SECONDS',
                        'DSH_PROXY_READ_SECONDS', 'SCRIPT_WRITER_STEP_SECONDS', 'STORYBOARD_STEP_SECONDS'):
                with self.subTest(key=key):
                    self.assertEqual(value(key), 240)
            bridge = value('SANDBOX_GATEWAY_TIMEOUT_SECONDS')
            self.assertGreater(bridge, value('GATEWAY_TOTAL_SECONDS') + value('GATEWAY_BODY_SECONDS'))
            self.assertGreater(value('SANDBOX_DSH_TIMEOUT_SECONDS'), bridge)
            validate()

    def test_sandbox_task_budgets_default_and_override_independently(self):
        import os
        from shared.runtime_config import value

        def budgets():
            return value('SANDBOX_REQUEST_BUDGET'), value('SANDBOX_TOKEN_BUDGET')

        with patch.dict(os.environ):
            os.environ.pop('XIAOBAI_SANDBOX_REQUEST_BUDGET', None)
            os.environ.pop('XIAOBAI_SANDBOX_TOKEN_BUDGET', None)
            self.assertEqual(budgets(), (200, 3000000))
            os.environ['XIAOBAI_SANDBOX_REQUEST_BUDGET'] = '18'
            self.assertEqual(budgets(), (18, 3000000))
            os.environ['XIAOBAI_SANDBOX_TOKEN_BUDGET'] = '95000'
            self.assertEqual(budgets(), (18, 95000))
            for key in ('SANDBOX_REQUEST_BUDGET', 'SANDBOX_TOKEN_BUDGET'):
                with patch.dict(os.environ, {'XIAOBAI_' + key: '0'}):
                    with self.assertRaises(ValueError):
                        budgets()

    def test_sandbox_pool_expiry_is_bounded_before_sdk_import(self):
        import os
        import subprocess
        import sys
        from shared.runtime_config import value
        for invalid in ('-1', '301', 'bad'):
            with patch.dict(os.environ, XIAOBAI_SANDBOX_SDK_KEEPALIVE_SECONDS=invalid):
                with self.assertRaises(ValueError):
                    validate()
        for limit in (0, 3, 300):
            with patch.dict(os.environ, XIAOBAI_SANDBOX_SDK_KEEPALIVE_SECONDS=str(limit)):
                self.assertEqual(value('SANDBOX_SDK_KEEPALIVE_SECONDS'), limit)
                env = dict(os.environ, E2B_KEEPALIVE_EXPIRY=str(limit))
                raw = subprocess.check_output([sys.executable, '-c',
                    'from e2b.api import limits; print(limits.keepalive_expiry)'],env=env,timeout=15)
                self.assertEqual(int(raw),limit)

    def test_legacy_generation_deadline_bounds(self):
        for limit in ('0','3601','5'):
            with patch.dict('os.environ', XIAOBAI_GENERATION_LEGACY_POLL_TIMEOUT_SECONDS=limit,
                            XIAOBAI_GENERATION_POLL_SECONDS='5'):
                with self.assertRaises(ValueError):
                    validate()

    def test_director_context_refresh_fits_model_deadline(self):
        with patch.dict('os.environ', {'XIAOBAI_DSH_WORKING_MEMORY_REFRESH_SECONDS':'15',
                                       'XIAOBAI_DSH_PROXY_TOTAL_SECONDS':'15'}):
            with self.assertRaisesRegex(ValueError, 'context refresh budget'):
                validate()

    def test_v6_deadlines_cover_original_response_and_analysis_budgets(self):
        for overrides, message in (
            ({'XIAOBAI_DSH_TOOL_TIMEOUT_SECONDS': '400'}, 'storyboard preparation'),
            ({'XIAOBAI_REFERENCE_ANALYSIS_TIMEOUT_SECONDS': '120'}, 'Reference analysis deadline'),
            ({'XIAOBAI_STORYBOARD_REVISION_HISTORY_BYTES': str(8 * 1024**2),
              'XIAOBAI_STORYBOARD_REVISION_STATE_BYTES': str(16 * 1024**2)}, 'history byte budget')):
            with self.subTest(overrides=overrides), patch.dict('os.environ', overrides):
                with self.assertRaisesRegex(ValueError, message):
                    validate()

    def test_admission_audit_configuration_is_bounded(self):
        with patch.dict('os.environ', {'XIAOBAI_ADMISSION_AUDIT_RETRY_SECONDS':'60',
                                       'XIAOBAI_ADMISSION_AUDIT_RETRY_MAX_SECONDS':'30'}):
            with self.assertRaisesRegex(ValueError,'retry maximum'):validate()
        for name, bad in (('GAP_SECONDS','0'),('QUERY_MS','10000'),('POLL_SECONDS','0')):
            with patch.dict('os.environ', {'XIAOBAI_ADMISSION_AUDIT_'+name:bad}):
                with self.assertRaises(ValueError):validate()

    def test_activity_refresh_policy_has_finite_validated_bounds(self):
        for name, invalid in (('BROWSER_STATE_REFRESH_RETRY_MS','0'),('BROWSER_STATE_REFRESH_RETRIES','6')):
            with patch.dict('os.environ',{'XIAOBAI_'+name:invalid}):
                with self.assertRaises(ValueError):validate()
        with patch.dict('os.environ',{'XIAOBAI_BROWSER_STATE_REFRESH_RETRIES':'0'}):validate()

    def test_provider_domains_cannot_overbook_global_capacity(self):
        for suffix in ('INFLIGHT_LIMIT','REQUESTS_PER_MINUTE'):
            with patch.dict('os.environ', {'XIAOBAI_PROVIDER_'+suffix:'3',
                    'XIAOBAI_PROVIDER_IMAGE_'+suffix:'2','XIAOBAI_PROVIDER_VIDEO_'+suffix:'2'}):
                with self.assertRaisesRegex(ValueError,'domain budgets'):validate()

    def test_category_thread_budgets_are_separate(self):
        with patch.dict('os.environ',{'XIAOBAI_MEDIA_WORKER_COUNT':'2',
             'XIAOBAI_CLUSTER_GENERATION_ADMISSION_SLOTS':'2',
             'XIAOBAI_CLUSTER_EDITING_ADMISSION_SLOTS':'6',
             'XIAOBAI_CLUSTER_IMAGE_GENERATION_ADMISSION_SLOTS':'0',
             'XIAOBAI_CLUSTER_DISCOVERY_ADMISSION_SLOTS':'4'}):
            self.assertEqual([media_slots(role)[0] for role in
                ('generation','editing','image_generation','discovery')],[1,3,0,2])

    def test_sse_lease_and_backoff_validation(self):
        with patch.dict('os.environ',{'XIAOBAI_SSE_RESERVATION_GRACE_SECONDS':'0'}):
            with self.assertRaises(ValueError): validate()
        with patch.dict('os.environ',{'XIAOBAI_SSE_RETRY_SECONDS':'60','XIAOBAI_BROWSER_SSE_RETRY_MS':'30000'}):
            with self.assertRaises(ValueError): validate()
    def test_harness_count_must_cover_workers(self):
        with patch.dict('os.environ', {'XIAOBAI_DSH_WORKER_COUNT':'4','XIAOBAI_CLUSTER_DSH_HARNESS_COUNT':'3'}):
            with self.assertRaises(ValueError): validate()
    def test_integer_shares_preserve_cluster_total(self):
        for total in (0, 1, 3, 8, 90):
            for count in (1, 2, 3, 10):
                parts = [share(total, count) for _ in range(count)]
                self.assertLessEqual(sum(parts), total)
                self.assertEqual(len(set(parts)), 1)

    def test_invalid_topology_fails(self):
        for count in (0, -1):
            with self.assertRaises(ValueError):
                share(8, count)

    def test_api_deployment_derives_identical_local_workers(self):
        from api.server import main
        with patch.dict('os.environ',{'XIAOBAI_API_INSTANCE_COUNT':'3','XIAOBAI_API_DEPLOYMENT_COUNT':'2'}),patch('api.server.uvicorn.run') as run:
            main();self.assertEqual(run.call_args.kwargs['workers'],1)
        with patch.dict('os.environ',{'XIAOBAI_API_INSTANCE_COUNT':'1','XIAOBAI_API_DEPLOYMENT_COUNT':'2'}):
            with self.assertRaises(ValueError):validate()

    def test_direct_pool_config_uses_cluster_floor_and_rejects_starvation(self):
        from shared.runtime_config import direct_slots, validate_direct_slots
        keys = ('sql','file','renew','verify','network','storage','dns')
        env = {'XIAOBAI_CLUSTER_DIRECT_' + k.upper() + '_SLOTS':str(i*3+5) for i,k in enumerate(keys)}
        env.update(XIAOBAI_MEDIA_WORKER_COUNT='3',XIAOBAI_CLUSTER_EXTERNAL_RECONCILE_SLOTS='5')
        with patch.dict('os.environ',env,clear=True):
            self.assertEqual(validate_direct_slots(),{key:i+1 for i,key in enumerate(keys)})
            for name in (*[k for k in env if k.endswith('_SLOTS')], 'XIAOBAI_PROVIDER_INFLIGHT_LIMIT'):
                with self.subTest(name=name), patch.dict('os.environ',{name:'2'}):
                    with self.assertRaises(ValueError):
                        validate_direct_slots()
            with patch.dict('os.environ',XIAOBAI_CLUSTER_DIRECT_DNS_SLOTS='3'):
                with self.assertRaisesRegex(ValueError,'DNS'):
                    validate_direct_slots()
            with patch.dict('os.environ',XIAOBAI_MEDIA_WORKER_COUNT='0'):
                self.assertFalse(any(direct_slots().values()))
            for raw in ('0','x','999999'):
                with patch.dict('os.environ',XIAOBAI_CLUSTER_DIRECT_STORAGE_SLOTS=raw):
                    with self.assertRaises(ValueError):
                        validate_direct_slots()

    def test_worker_uses_derived_capacity_including_zero(self):
        with patch.dict("os.environ", {"XIAOBAI_MEDIA_WORKER_COUNT": "3",
                                      "XIAOBAI_CLUSTER_GENERATION_ADMISSION_SLOTS": "2",
                                      "XIAOBAI_CLUSTER_GENERATION_POLL_SLOTS": "8"}):
            self.assertEqual(media_slots("generation"), (0, 2))

    def test_ingress_render_uses_cluster_share(self):
        with patch.dict("os.environ", {"XIAOBAI_INGRESS_INSTANCE_COUNT": "2",
                                      "XIAOBAI_CLUSTER_LOGIN_RPS": "11",
                                      "XIAOBAI_QUEUE_RETRY_SECONDS": "45"}):
            first, server = render()
            second, _ = render()
            self.assertNotIn('limit_req',first+server)
            self.assertNotIn('limit_conn',first+server)
            self.assertEqual(first, second)
            self.assertIn('proxy_pass http://xiaobai_ds_api/',server)
            self.assertIn('zone xiaobai_ds_api',first)
            self.assertIn('keepalive 1;',first)
            self.assertIn('error_page 502 504 = @xiaobai_ds_upstream_busy;',server)
            self.assertIn('add_header Retry-After 45 always;',server)

    def test_zero_ingress_upstream_share_is_standby_not_unlimited(self):
        with patch.dict('os.environ',{'XIAOBAI_INGRESS_INSTANCE_COUNT':'64',
                                     'XIAOBAI_API_INSTANCE_COUNT':'1',
                                     'XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'2',
                                     'XIAOBAI_CLUSTER_SSE_CONNECTION_LIMIT':'8',
                                     'XIAOBAI_CLUSTER_RESOURCE_CONNECTION_LIMIT':'0'}):
            http,_=render()
            self.assertIn('server 127.0.0.1:3458 down;',http)
            self.assertNotIn('max_conns=0',http)


if __name__ == "__main__":
    unittest.main()
