"""Direct-answer admissions with real API, SQL, director and cleanup evidence."""
from scripts import message_rejections
from scripts.real_machine_acceptance import evaluate_collected
from real_edit_acceptance import _save, runner_claim
from user_help_acceptance import HelpCapture, PHASES


class RejectionCapture(HelpCapture):
    def submission(self, client, receipt, count):
        status, point = message_rejections.CASES[self.selector]
        return self._emit(client.cid, 'case.assertion', operation=point, phase='submission',
                          trace_id=receipt['trace'], request_id=receipt['request'],
                          outcome='passed', expected_count=status, submit_count=count)

    def finish_rejection(self, client, result, refs, accepted):
        self.finished = True
        self.capture.finish(directory=self.directory)
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        _save(self.directory / 'collection.json', collection)
        if not result.get('cleanup_complete') or set(refs) != set(PHASES):
            raise ValueError('Incomplete original rejection lifecycle')
        rows = collection['observations']
        owned = [r for r in rows if r['identities'].get('conversation_id') == client.cid]
        if any(r['event'].startswith(('tool.', 'mcp.', 'job.', 'cli.')) for r in owned):
            raise ValueError('Unexpected tool during admission-only scenario')
        director = [r for r in owned if self.roles.get(r['source_id']) == 'dsh']
        for begin, end, key, field in (('turn.start', 'turn.end', 'turn_id', 'status'),
                                       ('model.http.start', 'model.http.end', 'model_request_id', 'outcome')):
            starts = [r['identities'].get(key) for r in director if r['event'] == begin]
            completed = [r for r in director if r['event'] == end]
            if (not starts or not all(starts) or len(starts) != len(set(starts))
                    or len(completed) != len(starts) or set(starts) != {r['identities'].get(key) for r in completed}
                    or any(r.get(field) != 'completed' for r in completed)
                    or any(r['identities'].get('turn_id') not in accepted for r in director if r['event'] in (begin, end))):
                raise ValueError('Unverified director execution in admission-only scenario')
        sources = [{'source_id': r['source_id']} for r in collection['sources']]
        errors = []
        for item in message_rejections.bind(self.selector, client.cid, rows).values():
            if self.roles.get(item['source_id']) != 'api':
                raise ValueError('Rejection was not observed in the API log')
            errors.append(dict(code=item['error_code'], phase=item['error_phase'], count=1,
                               reason=item['reason'], injection_point=item['injection_point'], data=item['data'],
                               observation_refs=[item['sha256']], recovery_asserted=True,
                               recovery_refs=[refs['execution'], refs['delivery'], refs['cleanup']]))
        claim = {'schema_version': 1, 'collection_scope': 'distributed',
                 'identities': {'conversation_id': client.cid},
                 'process_logs': {'complete': True, 'sources': sources, 'phases': PHASES,
                                  'phase_refs': {k:[v] for k,v in refs.items()}, 'errors': errors},
                 'tool_routing': {'complete': True, 'sources': sources, 'mode': 'not_applicable',
                                  'reason': 'Verified text-only director turns, no tool or media task',
                                  'agent_calls': 0, 'absence_asserted': True}}
        policy = {'schema_version': 1, 'log_phases': PHASES, 'agent_required': False,
                  'expected_errors': message_rejections.rules(self.selector)}
        gate = evaluate_collected({'selector': self.selector, 'acceptance_policy': policy,
                                   'suite_command': 'tests/run_real_user_chaos_matrix.py'}, claim, collection)
        _save(self.directory / 'review.json', {'gate': gate, 'claim': claim})
        result.update(acceptance=runner_claim(claim), passed=gate['status'] == 'passed')
