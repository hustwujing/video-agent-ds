"""Real owned HTTP and CLI processes; never contacts public sources or models."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_v6_bilibili_search_outcomes as http_cases
from shared import failure_diagnostics, telemetry
from shared.business import _forward_child_line
from shared.reference_response import safe_response_diagnostic
from scripts.real_machine_hooks import DirectToolEvidence

ROOT = Path(__file__).resolve().parents[1]


EXPECTED_ERRORS = [{
    'code': 'reference_source_unavailable', 'phase': 'reference_metadata',
    'injection_point': 'owned_malformed_reference_http', 'reason': 'invalid_response',
    'min_count': 13, 'max_count': 13,
    'expected_data_by_event': {'reference.search_outcome': {'retry_limit': 0}},
}, {
    'code': 'reference_source_unavailable', 'phase': 'reference_metadata',
    'injection_point': 'owned_search_verification_http', 'reason': 'verification_required',
    'min_count': 2, 'max_count': 2,
    'expected_data_by_event': {'reference.search_outcome': {'retry_limit': 0}},
}]

CHILD = '''import json, sys
from urllib.request import build_opener, ProxyHandler
from core.media_crawler import _bilibili_search_json
from shared.discovery_diagnostics import observe
from shared.http_read import read_body
opener = build_opener(ProxyHandler({}))
def fetch(url, headers, timeout, maximum):
    with opener.open(url, timeout=2) as response:
        return response.status, dict(response.headers), read_body(response, maximum, 2), url
@observe
def run():
    rows = _bilibili_search_json(fetch, sys.argv[1], {}, sys.argv[2])
    return {'status': 'no_reliable_result', 'candidates': rows}
print(json.dumps(run()))
'''


class ReferenceResponseDiagnostics(unittest.TestCase):
    def setUp(self):
        self.http = http_cases.BilibiliSearchOutcomes()
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def test_request_scoped_challenge_stops_only_subsequent_source_searches(self):
        from core import media_crawler
        from shared.discovery_diagnostics import observe
        @observe
        def search():
            self.assertFalse(media_crawler.search_bilibili_articles('first',http_fetcher=self.http.fetch))
            self.assertFalse(media_crawler.search_bilibili_articles('second',http_fetcher=self.http.fetch))
            self.assertFalse(media_crawler.search_bilibili_videos('third',http_fetcher=self.http.fetch))
            return dict(status='candidates_need_confirmation',video_candidates=[{'title':'other'}])
        self.http.replies['/type'] = 200, {'code':0,'data':{'v_voucher':'PRIVATE'}}
        with self.assertLogs('xiaobai.events',level='INFO') as logs:
            result = search()
        self.assertEqual(self.http.counts['/type'],1)
        self.assertEqual(result['warning_count'],1)
        self.assertEqual(result['video_candidates'],[{'title':'other'}])
        self.assertIn('B 站要求额外验证',result['user_message'])
        self.assertIn('从已返回的视频中选择参考',result['user_message'])
        self.assertNotIn('未能获取该来源',str(result))
        self.assertNotIn('PRIVATE',str(logs.output)+str(result))
        self.http.replies['/type'] = 200, {'code':0,'data':{'result':[]}}
        self.assertFalse(self.http.discover()['partial_result'])
        self.assertEqual(self.http.counts['/type'],2)

    def test_verification_marker_is_not_a_success_or_a_catch_all(self):
        for marker in [None, 1, '', '   ', {}, []]:
            self.http.replies['/type'] = 200, {'code': 0, 'data': {'v_voucher': marker}}
            with self.assertLogs('xiaobai.events', level='INFO'):
                result = self.http.discover(articles=True)
            self.assertEqual(result['warnings'][0]['reason'], 'invalid_response')
        for payload in ({'result': []}, {'result': [],'v_voucher': 'PRIVATE'}):
            self.http.replies['/type'] = 200, {'code': 0, 'data': payload}
            self.assertFalse(self.http.discover()['partial_result'])
        self.http.replies['/type'] = 200, {'code': -352, 'data': {'v_voucher': 'PRIVATE'}}
        with self.assertLogs('xiaobai.events', level='INFO'):
            self.assertEqual(self.http.discover()['warnings'][0]['reason'],'api_rejected')

    def test_real_response_failures_survive_cli_and_host(self):
        malformed = [
            (b'<html>PRIVATE_RESPONSE_COOKIE</html>', 'json', 'JSONDecodeError', {'body_kind': 'html'}),
            (b'\xffPRIVATE_RESPONSE_COOKIE', 'utf8', 'UnicodeDecodeError', {}),
            (b'{"code":', 'json', 'JSONDecodeError', {'json_position': 8}),
            ([], 'root', 'AttributeError', {'root_type': 'array'}),
            ({'data': {}}, 'api_code', 'ValueError', {'code_type': 'missing'}),
            ({'code': 'PRIVATE'}, 'api_code', 'ValueError', {'code_type': 'string'}),
            ({'code': 0, 'data': {}}, 'result', 'KeyError', {'result_type': 'missing'}),
            ({'code': 0, 'data': {'result': {}}}, 'result', 'ValueError', {'result_type': 'object'}),
            ({'code': 0, 'data': []}, 'result', 'TypeError', {'data_type': 'array'}),
            (b'', 'json', 'JSONDecodeError', {'body_kind': 'empty'}),
            (b'\x1f\x8b', 'decompress', 'EOFError', {}),
            (b'[' * 10000 + b']' * 10000, 'json', 'RecursionError', {}),
            (gzip.compress(b'PRIVATE' * 700000), 'decompress', 'ValueError', {}),
        ]
        valid = {'code': 0, 'data': {'result': []}}
        challenges = [({'code':0,'data':{'v_voucher':'PRIVATE'}}, 'result', None,
                       {'result_type':'missing'}, stage) for stage in ('article_search','video_search')]
        observed = []
        with DirectToolEvidence(self._testMethodName, {'job_id': 'owned-reference-host'}) as evidence:
            empty = (valid, None, None, {}, 'video_search')
            failures = [(*entry,'video_search') for entry in malformed]
            for value, phase, error_type, expected, stage in [empty, *failures, *challenges, empty]:
                with self.subTest(phase=phase, error_type=error_type, expected=expected):
                    self.http.replies['/type'] = 200, value
                    self.http.content_type = 'text/html' if expected.get('body_kind') == 'html' else 'application/json'
                    challenge = phase == 'result' and error_type is None
                    def invoke():
                        child = subprocess.run([sys.executable, '-c', CHILD,
                            f'http://127.0.0.1:{self.http.server.server_port}/type', stage], cwd=ROOT,
                            env={**os.environ, 'PYTHONPATH': str(ROOT / 'experiments/video-agent') + os.pathsep + str(ROOT),
                                 'XIAOBAI_DATA': self.http.temp.name, 'XIAOBAI_SERVICE': 'edit-cli',
                                 'XIAOBAI_LOG_LEVEL': 'INFO'}, timeout=15, check=True,
                            capture_output=True, text=True)
                        result = json.loads(child.stdout)
                        rows = [json.loads(line) for line in child.stderr.splitlines() if line.startswith('{')]
                        outcomes = [row for row in rows if row.get('event') == 'reference.search_outcome']
                        self.assertEqual(len(outcomes), int(phase is not None))
                        if phase:
                            original = outcomes[0]['response_diagnostic']
                            self.assertEqual(original['parse_phase'], phase)
                            if challenge:
                                self.assertNotIn('exception_type',original)
                                self.assertEqual(outcomes[0]['stage'],stage)
                                self.assertEqual(outcomes[0]['reason'],'verification_required')
                                self.assertEqual(result['warnings'][0]['reason'],'verification_required')
                                self.assertIn('B 站要求额外验证',result['user_message'])
                                self.assertEqual(outcomes[0]['retry_limit'],0)
                            else:
                                self.assertEqual(original['exception_type'],error_type)
                            self.assertEqual(original['response_status'], 200)
                            self.assertEqual(original['content_type'], self.http.content_type)
                            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
                            self.assertEqual(original['response_bytes'], len(raw))
                            self.assertEqual(original['response_sha256'], hashlib.sha256(raw).hexdigest())
                            for key, item in expected.items():
                                self.assertEqual(original[key], item)
                            self.assertLess(len(json.dumps(original)), 2048)
                            self.assertEqual(result['status'], 'search_incomplete')
                            self.assertEqual(result['warnings'][0]['data'], {})
                            private = Path(self.http.temp.name, 'diagnostics/discovery-failures.jsonl')
                            saved = json.loads(private.read_text().splitlines()[-1])
                            self.assertEqual(saved['reference'], result['warnings'][0]['reference'])
                            self.assertEqual(saved['response_diagnostic'], original)
                            self.assertNotIn('PRIVATE', json.dumps(saved) + child.stdout + child.stderr)
                        else:
                            self.assertEqual(result['status'], 'no_reliable_result')
                            self.assertFalse(result['partial_result'])
                        for row in outcomes:
                            _forward_child_line(json.dumps(row), 'reference-discover')
                        observed.append(outcomes)
                        return result
                    evidence.call('reference.cli', invoke,
                        lambda result: {'result_category': result['status'], 'result_count': len(result['candidates'])},
                        injection_point='owned_search_verification_http' if challenge else
                                        'owned_malformed_reference_http' if phase else None)

            def verify_calls():
                self.assertEqual([call['name'] for call in evidence.calls], ['reference.cli'] * 17)
                self.assertEqual(dict(self.http.counts), {'/type': 17})
                return {'submit_count': 17, 'expected_count': 17}

            def verify_host():
                faults = [row for row in evidence.collector.observations if row['signals']]
                self.assertEqual(len(faults), 15)
                for index,row in enumerate(faults):
                    self.assertEqual(row['identities']['job_id'], 'owned-reference-host')
                    self.assertEqual(row['injection_point'], 'owned_malformed_reference_http' if index<13
                                     else 'owned_search_verification_http')
                    self.assertEqual(row['reason'],'invalid_response' if index<13 else 'verification_required')
                self.assertEqual(sum(len(rows) for rows in observed), 15)
                return {'matched_count': 15, 'expected_count': 15}

            evidence.assertion('dedicated_tools_first', verify_calls)
            evidence.assertion('no_duplicate_side_effects', verify_calls)
            evidence.assertion('original_identity_preserved', verify_host)

    def test_bootstrap_and_nav_preserve_parse_phase_and_types(self):
        for endpoint, body, phase in (('/spi', b'\xff', 'utf8'),
                                      ('/nav', {'code': 0, 'data': {}}, 'nav_keys')):
            with self.subTest(endpoint=endpoint):
                original = self.http.replies[endpoint]
                self.http.replies[endpoint] = 200, body
                with self.assertLogs('xiaobai.events', level='INFO') as logs:
                    self.http.discover()
                rows = [json.loads(row.getMessage()) for row in logs.records]
                outcome = next(row for row in rows if row.get('event') == 'reference.search_outcome')
                self.assertEqual(outcome['response_diagnostic']['parse_phase'], phase)
                self.assertEqual(outcome['response_diagnostic']['response_status'], 200)
                self.http.replies[endpoint] = original

    def test_transport_and_diagnostic_storage_failure_do_not_change_outcome(self):
        self.http.interrupt = '/type', TimeoutError('PRIVATE_RESPONSE_COOKIE')
        with patch.object(failure_diagnostics, '_append', side_effect=OSError('owned full sink')), \
                self.assertLogs('xiaobai.events', level='INFO') as logs:
            result = self.http.discover()
        self.assertEqual(result['status'], 'search_incomplete')
        rows = [json.loads(row.getMessage()) for row in logs.records]
        outcome = next(row for row in rows if row.get('event') == 'reference.search_outcome')
        self.assertEqual(outcome['response_diagnostic'], {'parse_phase': 'transport', 'exception_type': 'TimeoutError'})
        self.assertNotIn('PRIVATE', json.dumps(rows))
        self.assertEqual(self.http.counts['/type'], 1)
        partial = next(row for row in rows if row.get('event') == 'discovery.partial_result')
        self.assertFalse(partial['warnings'][0]['evidence_saved'])

    def test_untrusted_child_schema_cannot_leak_payload_or_replace_host(self):
        diagnostic = {'parse_phase': 'json', 'exception_type': 'JSONDecodeError',
                      'response_status': 200, 'json_position': 3, 'root_type': 'object',
                      'cookie': 'PRIVATE', 'body': 'PRIVATE', 'job_id': 'PRIVATE',
                      'content_type': 'PRIVATE', 'response_sha256': 'PRIVATE',
                      'decoded_bytes': 2**60, 'response_bytes': True, 'data_type': []}
        expected = {'parse_phase': 'json', 'exception_type': 'JSONDecodeError',
                    'response_status': 200, 'json_position': 3, 'root_type': 'object'}
        self.assertEqual(safe_response_diagnostic(diagnostic), expected)
        line = json.dumps({'service': 'edit-cli', 'event': 'reference.search_outcome',
            'stage': 'video_search', 'reason': 'invalid_response', 'outcome': 'unavailable',
            'job_id': 'PRIVATE', 'response_diagnostic': diagnostic})
        with telemetry.bind(job_id='owned-host'), self.assertLogs('xiaobai.events', level='INFO') as logs:
            _forward_child_line(line, 'reference-discover')
        row = json.loads(logs.records[0].getMessage())
        self.assertEqual(row['response_diagnostic'], expected)
        self.assertEqual(row['job_id'], 'owned-host')
        self.assertNotIn('PRIVATE', json.dumps(row))


if __name__ == '__main__':
    unittest.main()
