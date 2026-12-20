"""Opt-in real-case hooks: execute actual calls/assertions, emit bounded references.

This module never starts services, creates an Agent, or infers successful checks
from final outputs. The outer runner independently captures and reviews all logs.
"""
import hashlib
import json
import logging
import sys
import uuid

from scripts.real_machine_acceptance import REQUIRED_CHECKS, SAFE_ID, MAX_RECORD_BYTES, _identities, ProcessCollector
from shared import telemetry
from shared.errors import safe_reason


COUNTS = frozenset({'http_status', 'submit_count', 'resource_count', 'result_count', 'result_revision',
                    'matched_count', 'expected_count', 'actual_bytes', 'model_completed', 'request_sent', 'revision', 'response_bytes', 'failed_attempt', 'retry_limit'})


def _counts(value):
    if (not isinstance(value, dict) or not value or set(value) - COUNTS or
            any(type(count) not in (int, bool) or not 0 <= count <= 2**63-1 for count in value.values())):
        raise ValueError('Evidence requires bounded observed numeric fields')
    return value


class DirectToolEvidence:
    """One selector, real direct tool calls, explicit executed assertions.

    Direct-tool mode never satisfies a manifest requiring a model/Agent. Hooks
    record neither inputs nor arbitrary result bodies. Scope is only the owned
    isolated process: callers needing remote logs must use distributed capture.
    """
    def __init__(self, selector, identities, *, stream=None):
        if not isinstance(selector, str) or not SAFE_ID.fullmatch(selector):
            raise ValueError('Invalid selector')
        self.identities = _identities(identities)
        if not self.identities or self.identities != identities:
            raise ValueError('Explicit valid original identities are required')
        self.selector, self.stream = selector, stream or sys.stdout
        self.calls, self.checks, self.phases = [], {}, {}
        self.closed = False
        self.collector = ProcessCollector(); self.collector.add_source('process_output')

    def _emit(self, event, **fields):
        if self.closed: raise RuntimeError('Evidence already closed')
        record = {'event': event, 'case': self.selector, **self.identities, **fields}
        raw = json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n'
        if len(raw.encode()) > 65536: raise ValueError('Evidence record budget exceeded')
        # A leading separator keeps unittest's partial "... " line out of the digest.
        self.stream.write('\n' + raw); self.stream.flush()
        self.collector.feed('process_output', raw.encode())
        return hashlib.sha256(raw.encode()).hexdigest()

    def __enter__(self):
        telemetry.configure()
        collector = self.collector
        class Capture(logging.Handler):
            def emit(self, record):
                collector.feed('process_output', (record.getMessage()+'\n').encode())
        self.handler = Capture()
        telemetry.log.addHandler(self.handler)
        self.context = telemetry.bind(case=self.selector, **self.identities)
        self.context.__enter__()
        ref = self._emit('case.phase', phase='execution', outcome='started')
        self.phases['execution'] = [ref]
        return self

    def call(self, name, invoke, summarize, *, failure=None, injection_point=None):
        if not SAFE_ID.fullmatch(name) or len(self.calls) >= 32:
            raise ValueError('Tool name/call budget invalid')
        call_id = uuid.uuid4().hex
        self._emit('tool.start', operation=name, call_id=call_id, phase='execution')
        context = telemetry.bind(case=self.selector, **self.identities, injection_point=injection_point, call_id=call_id)
        context.__enter__()
        try:
            result = invoke()
            summary = summarize(result)
            category = summary['result_category']
            if not isinstance(category, str) or not SAFE_ID.fullmatch(category):
                raise ValueError('Missing bounded result category')
            counts = _counts({key: value for key, value in summary.items() if key not in {'result_category','failure'}})
            returned_failure=summary.get('failure') or {}
            if set(returned_failure)-{'error_code','error_phase','side_effect_state','reason'}:
                raise ValueError('Invalid returned failure fields')
            for key in ('error_code','error_phase','side_effect_state'):
                if key in returned_failure and not SAFE_ID.fullmatch(returned_failure[key]):
                    raise ValueError('Invalid returned failure identity')
            if 'reason' in returned_failure:returned_failure['reason']=safe_reason(returned_failure['reason'])
        except BaseException as error:
            detail = failure(error) if failure else {}
            for key in ('error_code','error_phase','side_effect_state'):
                if key in detail and (not isinstance(detail[key],str) or not SAFE_ID.fullmatch(detail[key])):
                    raise ValueError('Invalid failure classification') from error
            metrics = _counts(detail.get('data', {'result_count':0}))
            ref = self._emit('tool.end', operation=name, call_id=call_id, outcome='failed', phase='execution',
                result_category='raised_exception', error_code=detail.get('error_code','case_tool_call_failed'),
                error_phase=detail.get('error_phase','execution'),reason=safe_reason(detail.get('reason','actual_call_or_result_check_failed')),
                side_effect_state=detail.get('side_effect_state','none'),injection_point=injection_point, **metrics)
            self.calls.append({'id':call_id,'call_id':call_id,'name':name,'outcome':'failed',
                               'observation_ref':ref,'observation_refs':[item['sha256'] for item in self.collector.observations
                               if item['identities'].get('call_id')==call_id and item['event'].startswith('tool.')],**self.identities})
            raise
        finally:
            context.__exit__(None,None,None)
        ref = self._emit('tool.end', operation=name, call_id=call_id, outcome='completed',
                         phase='execution', result_category=category, injection_point=injection_point, **counts, **returned_failure)
        self.calls.append({'id':call_id, 'call_id':call_id, 'name':name, 'outcome':'completed',
                           'observation_ref':ref,'observation_refs':[item['sha256'] for item in self.collector.observations
                           if item['identities'].get('call_id')==call_id and item['event'].startswith('tool.')], **self.identities})
        return result

    def mcp_reply(self, call, sequence, exit_code, error_code=None):
        """Bind each measured protocol reply to its original process call."""
        if (not self.calls or call is not self.calls[-1] or call['outcome'] != 'completed'
                or call['name'] != 'sandbox.mcp_exchange' or call['id'] != call['call_id']
                or type(sequence) is not int or sequence != call.get('reply_count',0)+1
                or not 1 <= sequence <= 32 or type(exit_code) is not int or not -255 <= exit_code <= 255
                or bool(exit_code) != (error_code is not None)):
            raise ValueError('Invalid MCP exchange or reply order')
        fields = dict(outcome='completed')
        if error_code is not None:
            if not isinstance(error_code,str) or not SAFE_ID.fullmatch(error_code):
                raise ValueError('Invalid MCP failure identity')
            fields = dict(outcome='failed',error_phase='mcp',error_code=error_code,
                          reason=error_code,injection_point=self.selector)
        ref = self._emit('mcp.reply',operation=call['name'],call_id=call['id'],phase='execution',
                         sequence=sequence,exit_code=exit_code,**fields)
        call['observation_refs'].append(ref)
        call['reply_count'] = sequence

    def assertion(self, name, verify):
        if name not in REQUIRED_CHECKS or name in self.checks:
            raise ValueError('Unknown or duplicate assertion')
        # verify must perform real assertions and return their measured counts.
        # An exception cannot create a successful assertion or complete claim.
        counts = _counts(verify())
        ref = self._emit('case.assertion', operation=name, outcome='passed', phase='execution', **counts)
        self.checks[name] = {'passed':True, 'evidence':'executed_assertion_with_observed_counts',
                             'observation_refs':[ref]}

    def __exit__(self, kind, error, traceback):
        try:
            complete = (kind is None and bool(self.calls) and set(self.checks) == set(REQUIRED_CHECKS)
                        and not self.collector.missing and len(self.collector.observations)<=2048)
            if kind:
                self._emit('case.failed', error_code='case_execution_failed', error_phase='execution',
                           reason='actual_execution_or_assertion_raised', phase='execution', outcome='failed')
            ref = self._emit('case.phase', phase='execution', outcome='completed' if complete else 'incomplete')
            self.phases['execution'].append(ref)
            errors = []
            recovery = [ref for check in self.checks.values() for ref in check['observation_refs']]
            for item in self.collector.observations:
                if not item['signals']: continue
                errors.append({'code':item.get('error_code'), 'phase':item.get('error_phase',item.get('phase')),
                    'count':1, 'reason':item.get('reason'), 'data':item['data'],
                    'injection_point':item.get('injection_point'), 'recovery_asserted':complete,
                    'observation_refs':[item['sha256']], 'recovery_refs':recovery if complete else []})
            evidence = {'schema_version':1,'collection_scope':'isolated_process','identities':self.identities,
                'process_logs':{'complete':complete,'sources':[{'source_id':'process_output'}],
                                'phases':list(self.phases),'phase_refs':self.phases,'errors':errors},
                'tool_routing':{'complete':complete,'sources':[{'source_id':'process_output'}],
                                'mode':'direct_tools','calls':self.calls,'checks':self.checks}}
            raw = json.dumps({'case':self.selector,'passed':complete,'acceptance':evidence}, ensure_ascii=True, separators=(',', ':'))
            if len(raw.encode()) > MAX_RECORD_BYTES:
                raw=json.dumps({'case':self.selector,'passed':False,'acceptance':{'schema_version':1,
                    'collection_scope':'isolated_process','process_logs':{'complete':False},'tool_routing':{'complete':False}}})
            self.stream.write('\n'+raw+'\n'); self.stream.flush(); self.closed=True
        finally:
            telemetry.log.removeHandler(self.handler)
            self.context.__exit__(kind,error,traceback)
        return False
