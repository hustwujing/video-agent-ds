"""Strict API, DSH, CLI and Media receipts for the two live V4 cases."""
from scripts import v4_live_denials
from director_flow_capture import DirectorCapture


class V4Capture(DirectorCapture):
    def record_workflow(self, report):
        requests = [q['result']['turn_id'] for q in report['requests']]
        turns = [row['id'] for row in report['turns']]
        jobs = report['jobs']
        self.denied = report['denied_requests']
        self.api_ids = set(requests)
        self.media_ids = set(turns) - self.api_ids
        self.script_edit = None
        if self.selector=='live_v4_reference_notice':
            if (len(turns)!=2 or requests!=turns[:1] or len(jobs)!=1 or len(report['steps'])!=1
                    or report['steps'][0]['observed'] is not True
                    or [v['id'] for v in report['steps'][0]['verdicts']] != [jobs[0]['id']]):
                raise ValueError('Reference notice requires original job, callback and visible notice')
        elif self.selector=='live_v4_script':
            if len(requests)!=4 or turns!=requests or jobs:
                raise ValueError('Unexpected script receipt identities')
            self.script_edit = requests[2]
        else:
            if (len(turns)!=7 or requests!=[turns[i] for i in (0,2,4,5,6)]
                    or [j['kind'] for j in jobs]!=['image_search','image_search']):
                raise ValueError('Expected original search, refresh and upload receipts')
        if len(self.api_ids)!=len(requests) or len({j['id'] for j in jobs})!=len(jobs):
            raise ValueError('Duplicate admission')
        self.record(report['conversation_id'],report['turns'],jobs,len(report['steps']))

    def verify_calls(self, rows, calls):
        for role, expected in [('api',self.api_ids),('media',self.media_ids)]:
            received = [r['identities'].get('turn_id') for r in rows if r['event']=='turn.enqueued'
                        and self.roles.get(r['source_id'])==role]
            if len(received)!=len(expected) or set(received)!=expected:
                raise ValueError('Original admission or media callback mismatch')
        if self.script_edit:
            edits = [r for r in rows if r['identities'].get('turn_id')==self.script_edit
                     and r['event'].startswith('cli.')]
            if (len(edits)!=2 or [r['event'] for r in edits]!=['cli.start','cli.end']
                    or any(r.get('operation')!='plan-patch' or self.roles.get(r['source_id'])!='dsh' for r in edits)
                    or edits[0]['source_id']!=edits[1]['source_id'] or edits[0]['line']>=edits[1]['line']
                    or edits[1]['data'].get('exit_code')!=0):
                raise ValueError('Missing original script patch')
            if any(c['turn_id']==self.script_edit for c in calls):
                raise ValueError('Unexpected tool during the deterministic patch')
            if sum(c['name']=='plan_init' for c in calls)!=1 or sum(c['name']=='ask_user' for c in calls)<2:
                raise ValueError('Missing script plan or catalog and script gates')
        else:
            timeline = list(self.turns)
            for index, name in [(0,'image_search'),(1,'ask_user'),(2,'image_search'),(3,'ask_user'),
                                (5,'ask_user'),(6,'read_file')]:
                if sum(c['name']==name and c['turn_id']==timeline[index] for c in calls)!=1:
                    raise ValueError('Incomplete search, refresh, selection or attached document read')
            if sum(c['name']=='image_search' for c in calls)!=2:
                raise ValueError('Unexpected extra search')

    def review_claim(self, rows, calls, claim, policy, case):
        self.verify_calls(rows,calls)
        case['suite_command']='tests/run_real_v4_workflows.py'
        policy.update(expected_errors=[v4_live_denials.POLICIES[self.selector]],agent_required=True)
        claim['denied_requests']=self.denied
        denied=v4_live_denials.bind(self.selector,claim['identities']['conversation_id'],self.denied,rows)
        if len(denied)!=policy['expected_errors'][0]['min_count']:
            raise ValueError('Original access or stale-script rejection not observed')
        for row in denied.values():
            if self.roles.get(row['source_id'])!='api':
                raise ValueError('Rejection is not from API')
            claim['process_logs']['errors'].append(dict(code=row['error_code'],phase=row['error_phase'],
                injection_point=row['injection_point'],count=1,reason=row['reason'],data=row['data'],
                observation_refs=[row['sha256']],recovery_asserted=True,
                recovery_refs=[self.refs['delivery'],self.refs['cleanup']]))
