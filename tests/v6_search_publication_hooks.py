"""Exact local-source fault policy and executed publication assertions."""
from functools import wraps

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db

SELECTOR = 'test_original_completion_persists_notice_and_history_preserves_it'
EXPECTED_ERRORS = {'test_original_completion_persists_notice_and_history_preserves_it': [{
    'code': 'reference_source_unavailable', 'phase': 'reference_metadata',
    'injection_point': 'owned_bilibili_search_http_412', 'reason': 'http_non200',
    'min_count': 2, 'max_count': 2,
    'expected_data_by_event': {'reference.search_outcome': {'http_status': 412, 'retry_limit': 0}},
}]}


def publication_evidence(method):
    @wraps(method)
    def run(case):
        case.publication_observations = []
        with DirectToolEvidence(case._testMethodName, {'trace_id': db.ident()}) as evidence:
            case.evidence = evidence
            result = method(case)

            def source_calls():
                case.assertEqual([row['name'] for row in evidence.calls],
                    ['reference.search', 'media.finish', 'history.decode'] * 4)
                case.assertEqual(dict(case.http.counts), {'/spi': 4, '/nav': 4, '/type': 4})
                case.assertEqual(len(case.publication_observations), 4)
                case.assertEqual([row['status'] for row in case.publication_observations], [412, 200, 412, 200])
                faults = [row for row in evidence.collector.observations if row['signals']]
                case.assertEqual(len(faults), 2)
                case.assertEqual({row['identities']['job_id'] for row in faults},
                    {row['job']['id'] for row in case.publication_observations if row['status'] == 412})
                for row in faults:
                    case.assertEqual((row['event'], row['error_code'], row['error_phase'], row['reason']),
                        ('reference.search_outcome', 'reference_source_unavailable', 'reference_metadata', 'http_non200'))
                    case.assertEqual(row['injection_point'], 'owned_bilibili_search_http_412')
                    case.assertEqual(row['data']['http_status'], 412)
                    case.assertEqual(row['data']['retry_limit'], 0)
                return {'submit_count': sum(case.http.counts.values()), 'expected_count': 12}

            def unique_completion():
                rows = case.publication_observations
                case.assertEqual(len({row['job']['id'] for row in rows}), 4)
                case.assertEqual([len(row['completed']) for row in rows], [1] * 4)
                case.assertEqual([row['stored']['status'] for row in rows], ['completed'] * 4)
                return {'result_count': sum(len(row['completed']) for row in rows), 'expected_count': 4}

            def original_identity():
                for row in case.publication_observations:
                    for key in ('id', 'conversation_id', 'turn_id', 'owner_id'):
                        case.assertEqual(row['stored'][key], row['job'][key])
                    case.assertEqual(row['public']['job_id'], row['job']['id'])
                    case.assertEqual(row['public']['kind'], row['job']['kind'])
                    case.assertEqual(row['public']['result'], db.decode(row['stored']['result']))
                    case.assertEqual(row['completed'][0]['turn_id'], row['job']['turn_id'])
                return {'matched_count': len(case.publication_observations), 'expected_count': 4}

            evidence.assertion('dedicated_tools_first', source_calls)
            evidence.assertion('no_duplicate_side_effects', unique_completion)
            evidence.assertion('original_identity_preserved', original_identity)
            return result
    return run
