"""Real private files and bounded native failure notification fault injection."""
import hashlib
import json
from diagnostic_capture import DiagnosticTrace
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from contextlib import nullcontext
import unittest
from unittest.mock import patch

from shared import director_diagnostics, failure_diagnostics, telemetry as obs
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from inbox import Inbox


class DirectorFailureEvidence(DiagnosticTrace, unittest.TestCase):
    def check_event(self, emit, operation, raw=None):
        events = [call.kwargs for call in emit.call_args_list if call.args[0]=='director.native_failure']
        self.assertEqual(len(events), 1)
        data = events[0]
        self.assertEqual((data['error_code'],data['error_phase'],data['side_effect_state']),
                         ('dsh_execution_failed','execution','unknown'))
        self.assertFalse(data['retryable'])
        self.assertEqual(data['result_count'],int(raw is not None))
        if raw is not None:
            self.assertEqual(data['evidence_sha256'], hashlib.sha256(raw).hexdigest())
            self.assertEqual(json.loads(raw)['trace_id'],self.trace_id)
        else:
            self.assertNotIn('evidence_sha256',data)
        self.verify_trace([operation],[e['trace_id'] for e in events],
                          [e['evidence_sha256'] for e in events if e['evidence_saved']],int(raw is not None))

    def test_info_mode_saves_only_sanitized_error_metadata(self):
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.object(failure_diagnostics,'DATA',Path(temp)),patch.object(obs,'event',wraps=obs.event) as emit:
            with obs.bind(trace_id=self.trace_id,conversation_id='owned-conversation',turn_id='a'*32):
                self.checked('director.record', lambda: director_diagnostics.record({'kind':'error','error':{'code':'STREAM_CLOSED',
                    'message':'stream ended before message_stop; token="private secret" https://host/path?secret=hidden',
                    'body':'NEVER_COPY_RESPONSE','stack':'NEVER_COPY_STACK'},'messages':['NEVER_COPY_PROMPT']},input_id='b'*32), lambda _: int(emit.call_args.kwargs['evidence_saved']))
            path=Path(temp)/'diagnostics/director-failures.jsonl'
            raw=path.read_text();row=json.loads(raw)
            self.assertEqual(row['native_error_code'],'STREAM_CLOSED');self.assertEqual(row['turn_id'],'b'*32)
            self.assertIn('message_stop',row['native_message'])
            for secret in ('private secret','hidden','NEVER_COPY'):self.assertNotIn(secret,raw)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.check_event(emit,'director.record',path.read_bytes())
            fields=emit.call_args.kwargs
            self.assertTrue(fields['evidence_saved']);self.assertNotIn('native_message',fields)
            self.assertEqual(fields['native_error_code'],'STREAM_CLOSED')

    def test_failed_sink_preserves_error_and_bounds_malformed_metadata(self):
        with patch.object(failure_diagnostics,'_append',side_effect=OSError('owned storage unavailable')),patch.object(obs,'event',wraps=obs.event) as emit:
            self.checked('director.record', lambda: director_diagnostics.record({'kind':'error','error':{'code':['invalid'],'message':'x'*100000}},input_id='bad'), lambda _: int(emit.call_args.kwargs['evidence_saved']))
        self.check_event(emit,'director.record')
        fields=emit.call_args.kwargs
        self.assertFalse(fields['evidence_saved']);self.assertEqual(fields['evidence_error_type'],'OSError')
        self.assertEqual(fields['native_error_code'],'unclassified')
        self.assertEqual(fields['error_code'],'dsh_execution_failed')

    def test_inbox_failure_is_logged_before_native_session_disposal(self):
        # Exercise the actual Inbox event loop; only its transport/receipt are
        # controlled. No production SQL writes or upstream calls.
        from threading import RLock
        notifications=iter([
            SimpleNamespace(method='session.event',payload={'event':{'type':'turn/end','data':{
                'inputTurnId':'b'*32,'reason':{'kind':'error','error':{'code':'STREAM_CLOSED','message':'stream ended'}}}}}),
            SimpleNamespace(method='session.status',payload={'status':'idle'})])
        subscription=SimpleNamespace(next=lambda:next(notifications))
        client=SimpleNamespace(subscribe_session_notifications=lambda _:nullcontext(subscription),session_prompt=lambda *a,**kw:'receipt')
        runtime=SimpleNamespace(harness=SimpleNamespace(client=client),inbox_lock=RLock(),seal=lambda:True)
        inbox=Inbox(runtime,{'id':'owned'}, {'id':'a'*32})
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.object(failure_diagnostics,'DATA',Path(temp)),patch('inbox._is_inbox_receipt',return_value=True),patch.object(inbox,'drain'),patch.object(obs,'event',wraps=obs.event) as emit:
            result=self.checked('director.inbox',lambda: inbox.run(
                SimpleNamespace(id='owned'),'owned',on_notification=lambda _:None),
                lambda reply: int(reply.finish_reason=='error'))
            self.assertEqual(result.finish_reason,'error');self.assertTrue(inbox.closed)
            row=json.loads((Path(temp)/'diagnostics/director-failures.jsonl').read_text())
            self.assertEqual(row['turn_id'],'b'*32);self.assertEqual(row['native_error_code'],'STREAM_CLOSED')
            self.check_event(emit,'director.inbox',(Path(temp)/'diagnostics/director-failures.jsonl').read_bytes())
            self.assertTrue(emit.call_args.kwargs['evidence_saved'])


if __name__=='__main__':unittest.main(verbosity=2)
