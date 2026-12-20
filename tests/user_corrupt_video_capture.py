"""Verify actual video_read dispatch, failed media probe, recovery and cleanup."""
from scripts import corrupt_video_evidence as probe
from scripts.real_machine_acceptance import REQUIRED_CHECKS, evaluate_collected
from real_edit_acceptance import _save, runner_claim
from user_help_acceptance import HelpCapture, PHASES


class CorruptVideoCapture(HelpCapture):
    def finish_probe(self, client, result, refs, callback):
        self.finished = True
        self.capture.finish(directory=self.directory)
        cid = client.cid
        rows = self.collector.observations
        errors = probe.match(rows, cid)
        owned = [r for r in rows if r['identities'].get('conversation_id') == cid]
        tools = [r for r in owned if r['event'].startswith(('tool.', 'mcp.'))]
        if (not result.get('cleanup_complete') or set(refs) != set(PHASES)
                or len(errors) != 3 or any(self.roles.get(r['source_id']) != 'media' for r in errors.values())
                or [r['event'] for r in tools] != ['mcp.start','mcp.end']
                or any(self.roles.get(r['source_id']) != 'dsh' for r in tools)
                or not any(self.roles.get(r['source_id']) == 'api' and r['event'] == 'turn.enqueued'
                           and r['identities'].get('turn_id') == client.last_turn_id for r in owned)):
            _save(self.directory / 'collection.json', self.collector.report())
            raise ValueError('Incomplete original probe, dispatch or cleanup evidence')
        for turn in (client.last_turn_id, callback):
            director = [r for r in owned if self.roles.get(r['source_id']) == 'dsh'
                        and r['identities'].get('turn_id') == turn
                        and r['event'] in ('turn.start','model.http.start','model.http.end','turn.end')]
            if ([r['event'] for r in director] != ['turn.start','model.http.start','model.http.end','turn.end']
                    or director[-1].get('status') != 'completed' or director[2].get('outcome') != 'completed'
                    or not director[1]['identities'].get('model_request_id')
                    or director[1]['identities'] != director[2]['identities']):
                raise ValueError('Unverified director dispatch or continuation')
        checks = {}
        for name in REQUIRED_CHECKS:
            ref = self._emit(cid, 'case.assertion', operation=name, phase='verification', outcome='passed',
                             matched_count=1, expected_count=1, turn_id=client.last_turn_id)
            checks[name] = dict(passed=True, evidence='one_video_read_call_and_original_job_callback',
                                observation_refs=[ref])
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        _save(self.directory / 'collection.json', collection)
        sources = [{'source_id': r['source_id']} for r in collection['sources']]
        faults = [dict(code=item['error_code'], phase=item['error_phase'], count=1,
                       reason=item['reason'], injection_point=probe.POINT, data=item['data'],
                       observation_refs=[item['sha256']], recovery_asserted=True,
                       recovery_refs=[refs['delivery'], refs['cleanup']]) for item in errors.values()]
        end = tools[1]
        call = dict(id=end['identities']['call_id'], name=end['operation'], outcome=end['outcome'],
                    observation_ref=end['sha256'], observation_refs=[r['sha256'] for r in tools],
                    **end['identities'])
        claim = dict(schema_version=1, collection_scope='distributed', identities=dict(conversation_id=cid),
                     process_logs=dict(complete=True, sources=sources, phases=PHASES,
                                       phase_refs={k:[v] for k,v in refs.items()}, errors=faults),
                     tool_routing=dict(complete=True, sources=sources, mode='agent', calls=[call], checks=checks))
        policy = dict(schema_version=1, log_phases=PHASES, agent_required=True, expected_errors=probe.RULES)
        gate = evaluate_collected(dict(selector=probe.SELECTOR, acceptance_policy=policy,
                                       suite_command='tests/run_real_user_chaos_matrix.py'), claim, collection)
        _save(self.directory / 'review.json', dict(gate=gate, claim=claim))
        result.update(acceptance=runner_claim(claim), passed=gate['status']=='passed')
