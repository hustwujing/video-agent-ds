"""No network or paid calls. Check raw HTTP and original V4 tool identities."""
import json
import unittest
from unittest.mock import Mock

from scripts.real_machine_acceptance import ProcessCollector
from scripts.v4_live_denials import bind
from v4_workflow_capture import V4Capture


class V4CaptureTests(unittest.TestCase):
    def setUp(self):
        self.cid='1'*32
        self.ids=[dict(trace_id=s*32,request_id=t*32) for s,t in [('2','3'),('4','5')]]
        self.base=dict(service='api',event='http.server.end',response_complete=True,
                       client_disconnected=False,timing_scope='http_response',conversation_id=self.cid)
        route='/api/conversations/{cid}/interactions/{gate_id}/'
        self.auth=dict(self.base,status=401,auth_rejection_reason='session_missing',error_phase='authorization',
                       method='GET',route=route+'media/{option_id}/{index}')
        self.stale=dict(self.base,status=409,method='POST',route=route+'responses')

    def rows(self, events):
        collector=ProcessCollector()
        collector.add_source('service_log_0','journal')
        for event in events:
            collector.feed('service_log_0',(json.dumps(event)+'\n').encode())
        collector.finish_source('service_log_0')
        return collector.observations

    def test_auth_requires_original_route_and_pair_of_independent_denials(self):
        events=[dict(self.auth,**ids) for ids in self.ids]
        def match(values, ids=None):
            return bind('live_v4_discovery',self.cid,ids or self.ids,self.rows(values))
        self.assertEqual(len(match(events)),2)
        self.assertFalse(match(events,self.ids[:1]*2))
        self.assertFalse(match(events+events))
        self.assertFalse(match(events[1:]))
        for field, value in [('route','/other'),('method','POST'),('conversation_id','f'*32),
                ('request_id','a'*32),('trace_id','f'*32),('auth_rejection_reason','session_revoked'),
                ('error_code','reference_source_unavailable'),('status',503),('response_complete',False),
                ('client_disconnected',True),('service','media-worker')]:
            self.assertFalse(match([dict(events[0],**{field:value}),events[1]]))

    def test_script_never_accepts_unrelated_http_conflict_or_upstream_failures(self):
        one=dict(self.stale,**self.ids[0])
        def match(event):
            return bind('live_v4_script',self.cid,self.ids[:1],self.rows([event]))
        self.assertEqual(len(match(one)),1)
        for changes in [dict(status=503),dict(method='GET'),dict(route='/another'),
                        dict(error_phase='input'),dict(error_code='provider_error'),dict(event='other')]:
            self.assertFalse(match(dict(one,**changes)))

    def test_local_edit_must_be_one_real_successful_patch_with_no_agent_call(self):
        v=V4Capture.__new__(V4Capture)
        v._emit=Mock()
        v.selector='live_v4_script'
        v.roles={'director':'dsh','api':'api'}
        report=dict(conversation_id=self.cid,turns=[dict(id=k,status='completed') for k in 'abcd'],
                    requests=[dict(result=dict(turn_id=k)) for k in 'abcd'],jobs=[],denied_requests=self.ids[:1],
                    steps=['edit_invalidates_original'])
        v.record_workflow(report)
        calls=[dict(name=name,turn_id=k) for k,name in [('a','ask_user'),('b','plan_init'),('b','ask_user')]]
        rows=[dict(event='turn.enqueued',identities=dict(turn_id=k),source_id='api') for k in 'abcd']
        for i,edge in enumerate(['start','end']):
            rows.append(dict(event='cli.'+edge,line=i,source_id='director',operation='plan-patch',
                             identities=dict(turn_id='c'),data=dict(exit_code=0)))
        v.verify_calls(rows,calls)
        for invalid in [rows[:-1],rows[1:],rows+[rows[0]],rows+[rows[-1]],
                        rows[:-1]+[dict(rows[-1],data=dict(exit_code=1))]]:
            with self.assertRaises(ValueError):
                v.verify_calls(invalid,calls)
        with self.assertRaises(ValueError):
            v.verify_calls(rows,calls+[dict(name='run_get',turn_id='c')])
