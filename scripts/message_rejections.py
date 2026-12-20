"""Match a deliberate user message rejection to one completed, traced API response."""
import re

CASES = {
    'user_reused_request_id_conflict': (409, 'reused_request_id'),
    'user_rapid_burst_capacity': (429, 'account_limit'),
    'user_missing_attachment': (404, 'missing_attachment'),
}


def rules(selector):
    status, point = CASES[selector]
    ruleset = [dict(code='message_rejected', phase='admission', injection_point=point,
                    min_count=1, max_count=1, expected_data={'status': status})]
    if status == 429:
        ruleset.append(dict(code='owner_limit_reached', phase='admission', injection_point=point,
                            min_count=1, max_count=1, expected_data={'http_status': status}))
    return ruleset


def observe(record, item):
    if record.get('service') != 'api':
        return
    if (item['event'] == 'http.server.end' and record.get('method') == 'POST'
            and record.get('route') == '/api/conversations/{cid}/messages'
            and record.get('timing_scope') == 'http_response' and record.get('response_complete') is True
            and record.get('client_disconnected') is False
            and (item['signals'] == ['status'] or (
                item['signals'] == ['status', 'structured_error'] and record.get('status') == 429
                and record.get('error_code') == 'queue_owner_full' and record.get('error_phase') == 'admission'
                and record.get('side_effect_state') == 'none' and record.get('retryable') is True))
            and record.get('status') in (404, 409, 429)):
        item['message_rejection'] = True
    if (item['event'] == 'admission.rejected' and item['signals'] == ['failed_event']
            and record.get('category') == 'dialogue' and record.get('reason') == 'account_limit'
            and type(record.get('personal_tasks')) is int and type(record.get('limit')) is int
            and 1 <= record['personal_tasks'] == record['limit'] <= 100):
        item['personal_tasks'] = record['personal_tasks']


def bind(selector, cid, rows):
    """Return only exact matches. Ambiguity leaves all original errors unattributed."""
    status, point = CASES[selector]
    receipt = [row for row in rows if row['event'] == 'case.assertion'
               and row['source_id'] in ('process_output', 'audit_assertions')
               and row.get('operation') == point and row.get('case') == selector
               and row.get('outcome') == 'passed' and row.get('phase') == 'submission'
               and row['identities'].get('conversation_id') == cid and not row['signals']]
    if not cid or len(receipt) != 1:
        return {}
    ids = receipt[0]['identities']
    if not all(re.fullmatch('[0-9a-f]{32}', ids.get(key, '')) for key in ('trace_id', 'request_id')):
        return {}
    matches = [row for row in rows if row['source_id'].startswith('service_log_')
               and all(row['identities'].get(k) == ids[k] for k in ('trace_id', 'request_id'))]
    response = [row for row in matches if row.get('message_rejection')
                and row['identities'].get('conversation_id') == cid and row['data'].get('status') == status]
    if len(response) != 1 or receipt[0]['data'].get('expected_count') != status:
        return {}
    end = response[0]
    common = dict(reason=point, injection_point=point, error_phase='admission')
    result = {end['sha256']: dict(end, error_code='message_rejected', **common)}
    if status == 429:
        limit = [row for row in matches if row.get('personal_tasks') == receipt[0]['data'].get('submit_count')
                 and row.get('personal_tasks') and row['source_id'] == end['source_id']
                 and row['line'] < end['line'] and row['identities'].get('conversation_id', cid) == cid]
        if len(limit) != 1:
            return {}
        item = limit[0]
        result[item['sha256']] = dict(item, error_code='owner_limit_reached', **common,
            identities={**item['identities'], 'conversation_id': cid},
            data={**item['data'], 'http_status': status}, related_observation_ref=end['sha256'])
    return result
