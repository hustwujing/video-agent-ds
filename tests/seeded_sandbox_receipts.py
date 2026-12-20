"""Verify SQL-seeded edit work against its original worker and sandbox events."""
from collections import Counter, defaultdict
import json
import os
import time

from real_edit_acceptance import SANDBOX_TOOLS, _save
from legacy_shoot_capture import ShootCapture, restart_inventory


def execution_calls(rows, snapshot, jid, media_source, gateway_source):
    cid = snapshot['conversation_id']
    job, = [j for j in snapshot['jobs'] if j['id']==jid]
    execution, = snapshot['executions']
    eid = execution['execution_id']
    if (job['status']!='completed' or job['kind']!='agent_edit' or job['conversation_id']!=cid
            or not eid or execution['conversation_id']!=cid or execution['job_id']!=jid
            or snapshot['providers'] or execution.get('script_diagnostics')
            or [(a['job_id'],a['state']) for a in snapshot['allocations']] != [(jid,'retired')]):
        raise ValueError('Unexpected task, allocation, script issue or provider submission')
    models = snapshot['models']
    if (not models or len({m['request_id'] for m in models})!=len(models)
            or any(m['execution_id']!=eid or m['job_id']!=jid or m['state']!='completed'
                   or m['conversation_id']!=cid for m in models)):
        raise ValueError('Missing or unresolved original gateway requests')
    upstream = [r for r in rows if r['event']=='sandbox.model_upstream'
                and r['identities'].get('job_id')==jid]
    if (any(r['source_id']!=gateway_source or r['data'].get('status')!=200 for r in upstream)
            or Counter(r['identities'].get('model_request_id') for r in upstream)
               !=Counter(m['request_id'] for m in models)):
        raise ValueError('Gateway observations do not match original SQL requests')
    calls = defaultdict(list)
    summaries = []
    sequences = set()
    edges = []
    for row in rows:
        ids = row['identities']
        if ids.get('job_id')!=jid:
            continue
        if row['event'] in ('job.start','job.end') and row['source_id']==media_source:
            edges.append(row)
        if row['source_id']=='audit_assertions' or not row['event'].startswith(('tool.','mcp.','sandbox.tool_summary')):
            continue
        seq = row['data'].get('sequence')
        if (row['source_id']!=media_source or ids.get('execution_id')!=eid
                or ids.get('conversation_id')!=cid or ids.get('turn_id')!=job['turn_id']
                or ids.get('execution_revision')!=str(execution['execution_revision'])
                or type(seq) is not int or not 0<seq<=execution['event_cursor'] or seq in sequences):
            raise ValueError('Unbound sandbox execution event')
        sequences.add(seq)
        if row['event']=='sandbox.tool_summary':
            summaries.append(row)
        else:
            calls[ids['call_id']].append(row)
    if (len(edges)<2 or edges[0]['event']!='job.start' or edges[-1]['event']!='job.end'
            or sum(e['event']=='job.end' for e in edges)!=1 or edges[-1].get('status')!='completed'):
        raise ValueError('Incomplete media job lifecycle')
    summary, = summaries
    expected=dict(submit_count=len(calls),result_count=len(calls),failed_attempt=0,used=0,
                  total=0,requested=0,expected_count=len(calls))
    if (not 1<=len(calls)<=512 or summary.get('outcome')!='completed'
            or summary['data']['sequence']!=max(sequences)
            or any(summary['data'].get(k)!=v for k,v in expected.items())):
        raise ValueError('Sandbox summary does not cover every original tool')
    reviewed = []
    for key, pair in calls.items():
        start,end = sorted(pair,key=lambda r:r['data']['sequence'])
        if (not key.startswith(eid+':') or start['event']!='tool.start' or end['event']!='tool.end'
                or start['identities']!=end['identities'] or start.get('operation')!=end.get('operation')
                or end.get('operation') not in SANDBOX_TOOLS or start.get('outcome')!='started'
                or end.get('outcome')!='completed' or end['data'].get('exit_code',0)!=0):
            raise ValueError('Missing, mismatched or failed original sandbox tool')
        reviewed.append(dict(id=key,name=end['operation'],outcome='completed',
                             observation_ref=end['sha256'],observation_refs=[start['sha256'],end['sha256']],
                             **end['identities']))
    return reviewed


def verified_tools(rows, snapshot, jid, media_source, gateway_source):
    execution, = snapshot['executions']
    final = execution['execution_revision']
    models = snapshot['models']
    receipts = [r for r in rows if r['identities'].get('job_id')==jid
                and r['event']=='sandbox.tool_summary']
    receipts.sort(key=lambda r:r['data']['sequence'])
    if (final not in (0,1) or len(receipts)!=final+1
            or [r['identities'].get('execution_revision') for r in receipts]!=[str(i) for i in range(final+1)]
            or receipts[-1]['identities'].get('execution_id')!=execution['execution_id']):
        raise ValueError('Sandbox revisions not completely observed')
    executions = {r['identities']['execution_id'] for r in receipts}
    if (len(executions)!=len(receipts) or executions!={m['execution_id'] for m in models}
            or len({m['request_id'] for m in models})!=len(models)):
        raise ValueError('Gateway execution identity mismatch')
    tools = []
    last_seq = 0
    for i, receipt in enumerate(receipts):
        eid = receipt['identities']['execution_id']
        subset = [m for m in models if m['execution_id']==eid]
        mids = {m['request_id'] for m in subset}
        part = dict(snapshot,models=subset,executions=[dict(execution,execution_revision=i,execution_id=eid)])
        local = []
        for row in rows:
            ids = row['identities']
            if ids.get('job_id')!=jid:
                continue
            if row['event']=='sandbox.model_upstream':
                if ids.get('model_request_id') not in {m['request_id'] for m in models}:
                    raise ValueError('Unrecorded gateway attempt')
                if ids.get('model_request_id') not in mids:
                    continue
            if row['event'].startswith(('tool.','mcp.','sandbox.tool_summary')) and row['source_id']!='audit_assertions':
                if ids.get('execution_id') not in executions:
                    raise ValueError('Unknown execution event')
                if ids['execution_id']!=eid:
                    continue
                if row['data'].get('sequence',0)<=last_seq:
                    raise ValueError('Prior revision event reused')
            local.append(row)
        tools.extend(execution_calls(local,part,jid,media_source,gateway_source))
        last_seq=receipt['data']['sequence']
    return tools


class SandboxCapture(ShootCapture):
    def save_snapshot(self, cid):
        from real_edit_acceptance import sql_snapshot
        snapshot = sql_snapshot(cid)
        if snapshot['conversation_id'] != cid:
            raise ValueError('Original sandbox conversation changed before cleanup')
        _save(self.directory/'sql.json', snapshot)
        self.snapshot = snapshot

    def running_tool(self, case, jid):
        # Observe only the captured inode without moving the collection cursor.
        _,_,fd,start,_ = next(item for item in self.capture.files if item[0]==self.media_source)
        offset = start.st_size
        deadline = time.monotonic()+180
        pending = {}
        tail = b''
        while time.monotonic()<deadline and offset-start.st_size<4*1024**2:
            block = os.pread(fd,65536,offset)
            if not block:
                if pending:
                    return next(iter(pending.values()))
                time.sleep(.25)
                continue
            offset += len(block)
            *lines,tail = (tail+block).split(b'\n')
            if len(tail)>131072:
                raise ValueError('Media observation line too large')
            for line in lines:
                if len(line)>131072:
                    raise ValueError('Media observation line too large')
                try:
                    event=json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(event,dict) or event.get('job_id')!=jid
                        or event.get('conversation_id')!=case['cid'] or event.get('turn_id')!=case['tid']):
                    continue
                if event.get('event')=='job.end':
                    raise ValueError('Sandbox completed before the control action')
                if event.get('event')=='tool.end':
                    pending.pop(event.get('call_id'),None)
                if (event.get('event')=='tool.start' and event.get('execution_revision')==0
                        and event.get('operation') in ('execute_bash','execute_python')
                        and event.get('outcome')=='started' and event.get('call_id')):
                    pending[event['call_id']]=dict(call_id=event['call_id'],execution_id=event['execution_id'],
                                                   sequence=event['sequence'])
        raise TimeoutError('Active sandbox tool not observed in the owned execution')

    def pool_receipt(self):
        if self.selector=='paid_edit_restart_mid_execution':
            attempt, = self.budget.report['attempts'][self.offset:]
            intent = attempt['restart_intent']
            if (intent['original'].get('sandbox_id')!=attempt['sandbox_id']
                    or intent['job_id']!=attempt['job_id']):
                raise ValueError('Restart changed the sandbox receipt')
            return restart_inventory(self.pool,intent)
        return self.pool.finish()

    def verify(self,result,rows):
        attempt, = self.budget.report['attempts'][self.offset:]
        jid,cid = attempt['job_id'],attempt['cid']
        changed = self.selector=='paid_edit_change_mind'
        revision = int(changed)
        fixture, = [f for f in self.budget.report['fixtures'] if f['identity']['cid']==cid]
        if (len(self.calls)!=1 or self.calls[0]['name']!='media.submit'
                or self.calls[0]['conversation_id']!=cid or self.calls[0]['turn_id']!=attempt['turn_id']
                or self.returned!=[jid] or attempt['state']!='completed' or not attempt['settled']
                or result.get('job_id')!=jid or result.get('allocation_attempts')!=1
                or not result.get('passed') or not result.get('text_verified')
                or not fixture['cleanup_complete'] or fixture['identity']['tid']!=attempt['turn_id']
                or attempt['revisions']!={'revision':revision,'execution_revision':revision}
                or self.budget.report['credit_budget']['blocked']):
            return False
        job, = self.snapshot['jobs']
        if (job['turn_id']!=attempt['turn_id'] or self.snapshot['conversation_id']!=cid
                or self.snapshot['executions'][0]['execution_revision']!=revision):
            return False
        gateway = 'service_log_' + str(self.logs.index((self.pool.data/'logs/model-gateway.log').resolve()))
        self.calls.extend(verified_tools(rows,self.snapshot,jid,self.media_source,gateway))
        started = attempt['active_tool']
        starts = [r for r in rows if r['event']=='tool.start' and r['source_id']==self.media_source
                  and r['identities'].get('call_id')==started['call_id']]
        return (len(starts)==1 and starts[0]['identities'].get('execution_revision')=='0'
                and starts[0]['data']['sequence']==started['sequence']
                and any(call['id']==started['call_id'] and call.get('execution_id')==started['execution_id']
                        for call in self.calls))
