"""Actual owned CLI processes; original upload and reconciliation failures remain distinct."""
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
from core import media_ops
from shared import telemetry
from shared.business import _forward_child_line
from shared.errors import OperationError
from scripts.real_machine_hooks import DirectToolEvidence

EXPECTED_ERRORS = [
    {'code':'provider_asset_upload_failed','phase':'provider_input_transfer',
     'injection_point':'owned_asset_cli_failures','min_count':3,'max_count':3,'expected_data':{'exit_code':1}},
    {'code':'provider_asset_query_failed','phase':'provider_input_transfer',
     'injection_point':'owned_asset_cli_failures','min_count':2,'max_count':2,'expected_data':{'exit_code':1}},
    {'code':'provider_asset_receipt_failed','phase':'provider_input_transfer',
     'injection_point':'owned_asset_cli_failures','min_count':1,'max_count':1,'expected_data':{'exit_code':0}},
]


CLI = '''import json, os, sys
from pathlib import Path
root=Path(os.environ['OWNED_ASSET_FIXTURE'])
mode=os.environ['OWNED_ASSET_MODE']
action='upload' if 'upload' in sys.argv else 'query'
with (root/'calls.jsonl').open('a') as out:out.write(json.dumps({'action':action})+'\\n')
if action=='upload':
    (root/'name').write_text(sys.argv[sys.argv.index('--name')+1])
if mode=='malformed' and action=='upload':
    print('{"ok":');sys.exit(1)
if mode=='receipt' and action=='upload':
    print(json.dumps({'ok':True,'data':{'asset':{'id':'owned'}}}));sys.exit(0)
if mode=='recovered' and action=='query':
    print(json.dumps({'ok':True,'data':{'items':[{'id':'owned','name':(root/'name').read_text(),
            'url':'https://fixture.example/asset.png'}]}}));sys.exit(0)
code='CONTENT_POLICY' if action=='upload' else 'PERMISSION_DENIED'
print(json.dumps({'ok':False,'error':{'code':code,'http_status':403,
    'message':'owned refusal token=PRIVATE_KEY prompt=PRIVATE_PROMPT',
    'details':{'backend_code':'ASSET_DENIED'}}}));sys.exit(1)
'''


class ProviderAssetDiagnostics(unittest.TestCase):
    def setUp(self):
        folder = ROOT / '.data/tmp'
        folder.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=folder)))
        executable = self.root / 'updream'
        executable.write_text('#!' + sys.executable + '\n' + CLI)
        executable.chmod(0o700)
        self.input = self.root / 'input.png'
        self.input.write_bytes(b'owned fixture')
        self.enterContext(patch.dict(os.environ, {'PATH':str(self.root) + os.pathsep + os.environ['PATH'],
                                                'OWNED_ASSET_FIXTURE':str(self.root)}))
        self.enterContext(patch.object(media_ops, '_seed_existing_upload_cache', return_value={}))

    def test_real_upload_query_parse_and_receipt_causes_survive_host_boundary(self):
        with DirectToolEvidence(self._testMethodName, {'job_id':'owned-asset-upload-host'}) as evidence:
            for mode in ('rejected', 'malformed', 'receipt', 'recovered'):
                def invoke():
                    with patch.dict(os.environ, {'OWNED_ASSET_MODE':mode}), \
                            self.assertLogs('xiaobai.events', level='INFO') as logs:
                        try:
                            value = media_ops.upload_asset_cached(self.input, self.root / (mode + '.json'), 'owned-project')
                        except OperationError as error:
                            self.assertNotEqual(mode, 'recovered')
                            value = {'failed':True, 'code':error.failure.code}
                    rows = [json.loads(row.getMessage()) for row in logs.records]
                    self.assertEqual(len(rows), 1 if mode in ('receipt', 'recovered') else 2)
                    upload = rows[0]
                    if mode in ('rejected', 'recovered'):
                        self.assertEqual(upload['upstream_error_code'], 'CONTENT_POLICY')
                        self.assertEqual(upload['backend_code'], 'ASSET_DENIED')
                        self.assertEqual(upload['diagnostic']['http_status'], 403)
                    if mode == 'malformed':
                        self.assertEqual(upload['reason'], 'invalid_json')
                        self.assertEqual(upload['diagnostic']['exception_chain'][0]['type'], 'JSONDecodeError')
                    if mode == 'receipt':
                        self.assertEqual(upload['reason'], 'missing_asset_url')
                        self.assertEqual(value['code'], 'provider_asset_receipt_invalid')
                    if len(rows) == 2:
                        self.assertEqual(rows[1]['event'], 'provider.asset_query.failed')
                        self.assertEqual(rows[1]['upstream_error_code'], 'PERMISSION_DENIED')
                    if mode == 'recovered':
                        self.assertEqual(value['asset_id'], 'owned')
                    self.assertNotIn('PRIVATE_KEY', json.dumps(rows))
                    self.assertNotIn('PRIVATE_PROMPT', json.dumps(rows))
                    # Exercise the actual child projection; assert host identity wins.
                    host = []
                    class Capture(logging.Handler):
                        def emit(self, record):
                            host.append(json.loads(record.getMessage()))
                    handler = Capture()
                    telemetry.log.addHandler(handler)
                    try:
                        for row in rows:
                            _forward_child_line(json.dumps({**row, 'service':'edit-cli', 'job_id':'spoofed'}), 'run-generation')
                    finally:
                        telemetry.log.removeHandler(handler)
                    self.assertEqual(len(host), len(rows))
                    for child, row in zip(rows, host):
                        self.assertEqual(row['job_id'], 'owned-asset-upload-host')
                        self.assertEqual(row['diagnostic'], child['diagnostic'])
                        self.assertEqual(row.get('upstream_error_code'), child.get('upstream_error_code'))
                    return {'count':len(host)}
                evidence.call('asset.cli', invoke,
                    lambda result: {'result_category':'diagnosed', 'result_count':result['count']},
                    injection_point='owned_asset_cli_failures')

            def verify_calls():
                calls = [json.loads(line)['action'] for line in (self.root / 'calls.jsonl').read_text().splitlines()]
                self.assertEqual(calls, ['upload','query','upload','query','upload','upload','query'])
                return {'submit_count':len(calls), 'expected_count':7}
            def verify_identity():
                self.assertEqual([call['job_id'] for call in evidence.calls], ['owned-asset-upload-host']*4)
                return {'matched_count':4, 'expected_count':4}
            evidence.assertion('dedicated_tools_first', verify_calls)
            evidence.assertion('no_duplicate_side_effects', verify_calls)
            evidence.assertion('original_identity_preserved', verify_identity)

    def test_diagnostic_sink_failure_does_not_block_original_reconciliation(self):
        with patch.dict(os.environ, {'OWNED_ASSET_MODE':'recovered'}), \
                patch.object(telemetry, 'event', side_effect=OSError('owned unavailable sink')):
            result = media_ops.upload_asset_cached(self.input, self.root / 'cache.json', 'owned-project')
        self.assertEqual(result['asset_id'], 'owned')
        with patch.object(media_ops.subprocess, 'run', side_effect=AssertionError('cache hit must not resubmit')):
            self.assertTrue(media_ops.upload_asset_cached(self.input, self.root / 'cache.json', 'owned-project')['cache_hit'])


if __name__ == '__main__':
    unittest.main()
