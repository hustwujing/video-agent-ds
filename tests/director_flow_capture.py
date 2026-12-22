"""Cross-check owned API turns, director tool calls and terminal SQL receipts."""
from collections import defaultdict

from scripts.real_machine_acceptance import REQUIRED_CHECKS, evaluate_collected
from real_edit_acceptance import _save, runner_claim
from user_help_acceptance import HelpCapture, PHASES

CATALOG = {'catalog_search', 'catalog_get', 'run_get', 'run_list', 'report_progress'}
ROUTES = {
    'user_conflicting_requirements': {'run_list','ask_user','report_progress'},
    'user_ambiguous_flip_flop': CATALOG | {'ask_user'},
    'user_duplicate_click': set(),
    'user_restart_and_resume': set(),
    'live_v4_script': CATALOG | {'ask_user','plan_init','read_file'},
    'live_v4_reference_notice': {'reference_discover','ask_user','report_progress','catalog_search','catalog_get'},
    'live_v4_discovery': {'ask_user','image_search','read_file','report_progress','asset_list'},
    'user_wrong_type_attachment': {'asset_list','read_file','report_progress','ask_user'},
    'user_cancel_and_resume': set(),
    'user_complex_plan_only': CATALOG | {'ask_user','plan_init','plan_patch','read_file'},
    'director_native_tool_first': CATALOG,
    'director_extract_qc_continuation': CATALOG | {'extract_qc'},
    'exact_reference_video_audit': CATALOG | {'asset_list','ask_user'},
}


def reviewed_calls(rows, roles, selector, turns):
    grouped = defaultdict(list)
    for row in rows:
        if not row['event'].startswith(('mcp.', 'tool.')):
            continue
        ids = row['identities']
        if (roles.get(row['source_id']) != 'dsh' or not ids.get('call_id')
                or ids.get('turn_id') not in turns or row.get('operation') not in ROUTES[selector]):
            raise ValueError('Unexpected director tool route or missing original call identity')
        grouped[ids['call_id']].append(row)
    calls = []
    for key, pair in grouped.items():
        if (len(pair) != 2 or [r['event'] for r in pair] != ['mcp.start','mcp.end']
                or pair[0]['identities'] != pair[1]['identities'] or pair[0]['operation'] != pair[1]['operation']
                or pair[0]['source_id'] != pair[1]['source_id'] or pair[0]['line'] >= pair[1]['line']
                or pair[0].get('outcome') != 'started' or pair[1].get('outcome') != 'completed'):
            raise ValueError('Unpaired or unsuccessful original director tool call')
        end = pair[1]
        calls.append(dict(id=key, name=end['operation'], outcome='completed', observation_ref=end['sha256'],
                          observation_refs=[r['sha256'] for r in pair], **end['identities']))
    names = [call['name'] for call in calls]
    if selector == 'user_complex_plan_only' and (names.count('plan_init') != 1
            or 'ask_user' not in names or names.index('ask_user') > names.index('plan_init')):
        raise ValueError('Missing catalog consent before unique plan creation')
    if selector == 'director_native_tool_first' and not {'catalog_get','catalog_search'}.intersection(names):
        raise ValueError('Missing real catalog lookup')
    if selector == 'live_v4_reference_notice' and (names.count('reference_discover') != 1
            or not any(c['name']=='reference_discover' and c['turn_id']==next(iter(turns)) for c in calls)):
        raise ValueError('Missing unique reference discovery from user turn')
    if selector == 'director_extract_qc_continuation' and names.count('extract_qc') != 1:
        raise ValueError('Missing unique QC action')
    return calls


class DirectorCapture(HelpCapture):
    def record(self, cid, turns, jobs, visible):
        if not turns or len(turns)>8 or len({r['id'] for r in turns}) != len(turns) or not visible:
            raise ValueError('Missing or excessive original turns or empty response')
        if self.selector == 'user_restart_and_resume' and (
                len(turns) != 2 or any(r.get('source') != 'user' for r in turns)):
            raise ValueError('Expected two original user turns across restart')
        states = [r['status'] for r in turns]
        if self.selector == 'user_cancel_and_resume':
            if states != ['cancelled','completed']:
                raise ValueError('Cancellation did not precede recovery')
        elif set(states) != {'completed'}:
            raise ValueError('Incomplete original director work')
        kinds = {'director_extract_qc_continuation':'extract_qc','exact_reference_video_audit':'video_read'}
        expected = [kinds[self.selector]] if self.selector in kinds else []
        if self.selector=='live_v4_reference_notice':
            expected=['reference_discover']
        if self.selector=='live_v4_discovery':
            expected=['image_search','image_search']
        if [r['kind'] for r in jobs] != expected or any(r['status'] != 'completed' for r in jobs):
            raise ValueError('Unexpected media work in real director scenario')
        self.turns = {r['id']:r['status'] for r in turns}
        self.jobs = {r['id'] for r in jobs}
        self.refs = {}
        for phase, data in [('submission',dict(submit_count=len(turns))), ('execution',dict(result_count=len(turns),
                resource_count=len(jobs))), ('delivery',dict(result_count=int(visible)))]:
            self.refs[phase] = self._emit(cid, 'case.assertion', operation='verify_' + phase,
                phase=phase, outcome='passed', turn_id=turns[-1]['id'], **data)

    def finish_flow(self, result):
        if self.finished or result.get('cleanup_complete') is not True:
            raise ValueError('Missing owned cleanup or already closed')
        self.finished = True
        cid = result['conversation_id']
        self.refs['cleanup'] = self._emit(cid, 'case.assertion', operation='verify_cleanup', phase='cleanup',
                                           outcome='passed', matched_count=1)
        self.capture.finish(directory=self.directory)
        rows = [r for r in self.collector.observations if r['identities'].get('conversation_id') == cid]
        _save(self.directory / 'raw-review.json', self.collector.report())
        if self.selector.startswith('user_') or self.selector == 'director_native_tool_first':
            accepted = {r['identities'].get('turn_id') for r in rows if r['event']=='turn.enqueued'
                        and self.roles.get(r['source_id'])=='api'}
            if accepted != set(self.turns):
                raise ValueError('API admissions do not match original turns')
        for event in ('job.start','job.end'):
            found = [r for r in rows if r['event']==event and self.roles.get(r['source_id'])=='media']
            if (len(found)!=len(self.jobs) or {r['identities'].get('job_id') for r in found} != self.jobs
                    or event=='job.end' and any(r.get('status')!='completed' for r in found)):
                raise ValueError('Media worker attempts or results do not match original jobs')
        for tid,state in self.turns.items():
            director = [r for r in rows if self.roles.get(r['source_id'])=='dsh'
                        and r['identities'].get('turn_id')==tid]
            if not director and state=='cancelled':
                continue
            edges = [r for r in director if r['event'] in ('turn.start','turn.end')]
            if ([r['event'] for r in edges]!=['turn.start','turn.end'] or edges[-1].get('status')!=state
                    or edges[0]['source_id']!=edges[1]['source_id'] or edges[0]['line']>=edges[1]['line']):
                raise ValueError('Director lifecycle does not match SQL')
            starts = [r['identities'].get('model_request_id') for r in director if r['event']=='model.http.start']
            ends = [r for r in director if r['event']=='model.http.end']
            local_patch = self.selector=='live_v4_script' and tid==self.script_edit
            if (not all(starts) or len(set(starts))!=len(starts) or (state=='completed' and not starts and not local_patch)
                    or (local_patch and starts)
                    or starts != [r['identities'].get('model_request_id') for r in ends]
                    or state=='completed' and any(r.get('outcome')!='completed' for r in ends)):
                raise ValueError('Model request receipts incomplete')
        calls = reviewed_calls(rows, self.roles, self.selector, self.turns)
        checks = {}
        if self.selector == 'live_v4_reference_notice':
            for role, tid in zip(('api','media'), self.turns):
                received = [r['identities'].get('turn_id') for r in rows if r['event']=='turn.enqueued'
                            and self.roles.get(r['source_id'])==role]
                if received != [tid]:
                    raise ValueError('Search or callback admission mismatch')
        if calls:
            for name in REQUIRED_CHECKS:
                ref = self._emit(cid, 'case.assertion', operation=name, phase='verification', outcome='passed',
                                 matched_count=len(calls), expected_count=len(calls), resource_count=len(self.jobs))
                checks[name] = dict(passed=True, evidence='original_sql_turns_jobs_and_ordered_mcp_pairs',
                                    observation_refs=[ref])
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        _save(self.directory / 'collection.json', collection)
        sources = [{'source_id':r['source_id']} for r in collection['sources']]
        route = (dict(mode='agent', calls=calls, checks=checks) if calls else
                 dict(mode='not_applicable', absence_asserted=True, agent_calls=0,
                      reason='No MCP or tool calls in the original director logs'))
        claim = dict(schema_version=1, collection_scope='distributed', identities=dict(conversation_id=cid),
            process_logs=dict(complete=True, sources=sources, phases=PHASES,
                              phase_refs={k:[v] for k,v in self.refs.items()}, errors=[]),
            tool_routing=dict(complete=True, sources=sources, **route))
        policy = dict(schema_version=1, log_phases=PHASES, agent_required=False, expected_errors=[])
        case = dict(selector=self.selector, acceptance_policy=policy)
        if self.selector in ('live_v4_script','live_v4_discovery'):
            self.review_claim(rows,calls,claim,policy,case)
        gate = evaluate_collected(case, claim, collection)
        self.gate_status = gate['status']
        _save(self.directory / 'review.json', dict(gate=gate, claim=claim))
        result.update(acceptance=runner_claim(claim), passed=gate['status']=='passed')
