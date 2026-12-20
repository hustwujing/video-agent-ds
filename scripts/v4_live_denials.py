"""Bind deliberate live V4 denials only to their exact original HTTP receipts."""
import re

POLICIES = {
    'live_v4_script':dict(code='interaction_http_conflict',phase='interaction_response',
                          injection_point='superseded_script_card',min_count=1,max_count=1,expected_data=dict(status=409)),
    'live_v4_discovery':dict(code='session_missing',phase='authorization',
                             injection_point='anonymous_card_preview',min_count=2,max_count=2,expected_data=dict(status=401)),
}


def observe(record, observation):
    if (record.get('service')!='api' or record.get('event')!='http.server.end'
            or record.get('response_complete') is not True or record.get('client_disconnected') is not False
            or record.get('timing_scope')!='http_response' or observation.get('signals')!=['status']):
        return
    base = '/api/conversations/{cid}/interactions/{gate_id}/'
    if (record.get('method')=='GET' and record.get('route')==base+'media/{option_id}/{index}'
            and record.get('status')==401 and record.get('auth_rejection_reason')=='session_missing'
            and record.get('error_phase')=='authorization'):
        observation['v4_denial'] = 'live_v4_discovery'
    if (record.get('method')=='POST' and record.get('route')==base+'responses'
            and record.get('status')==409 and not record.get('error_phase')):
        observation['v4_denial'] = 'live_v4_script'


def bind(selector, cid, identities, rows):
    policy = POLICIES.get(selector)
    if (not policy or not isinstance(identities,list) or len(identities)!=policy['min_count']
            or not isinstance(cid,str) or not re.fullmatch('[0-9a-f]{32}',cid)):
        return {}
    bound = {}
    requests = set()
    for expected in identities:
        if (not isinstance(expected,dict) or set(expected)!={'trace_id','request_id'}
                or any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{32}',v) for v in expected.values())
                or expected['request_id'] in requests):
            return {}
        requests.add(expected['request_id'])
        found = [r for r in rows if r.get('v4_denial')==selector and r['source_id'].startswith('service_log_')
                 and r['identities'].get('conversation_id')==cid
                 and all(r['identities'].get(k)==v for k,v in expected.items())]
        if len(found)!=1:
            return {}
        item = found[0]
        bound[item['sha256']] = dict(item,error_code=policy['code'],error_phase=policy['phase'],
                                      reason=policy['injection_point'],injection_point=policy['injection_point'])
    return bound
