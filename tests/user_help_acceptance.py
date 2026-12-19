"""Bind a tool-free director reply to deployed service logs and owned account cleanup."""
from real_edit_acceptance import EditCapture, _save, runner_claim
from scripts.real_machine_acceptance import evaluate_collected


PHASES = ['submission', 'execution', 'delivery', 'cleanup']


def verify_path(observations, roles, cid, tid):
    if not cid or not tid:
        raise ValueError('Missing conversation or accepted input')
    owned = [r for r in observations if r['identities'].get('conversation_id') == cid]
    if not any(roles.get(r['source_id']) == 'api' for r in owned):
        raise ValueError('Missing original API observations')
    if any(r['event'].startswith(('tool.', 'mcp.', 'job.', 'cli.')) for r in owned):
        raise ValueError('Unexpected tool, command or media job during a direct answer')
    director = [r for r in owned if roles.get(r['source_id']) == 'dsh'
                and r['event'] in ('turn.start', 'turn.end', 'model.http.start', 'model.http.end')]
    if ([r['event'] for r in director] != ['turn.start', 'model.http.start', 'model.http.end', 'turn.end']
            or any(r['identities'].get('turn_id') != tid for r in director)
            or len({r['source_id'] for r in director}) != 1
            or len({r['line'] for r in director}) != 4
            or [r['line'] for r in director] != sorted(r['line'] for r in director)):
        raise ValueError('Expected a single original director request within the accepted turn')
    request_id = director[1]['identities'].get('model_request_id')
    if (not request_id or director[2]['identities'].get('model_request_id') != request_id
            or director[2].get('outcome') != 'completed' or director[3].get('status') != 'completed'):
        raise ValueError('Original director request or turn completion not verified')
    return [r['sha256'] for r in director]


class HelpCapture(EditCapture):
    def phase(self, client, phase, **counts):
        if phase not in PHASES:
            raise ValueError('Unexpected help case phase')
        return self._emit(client.cid, 'case.assertion', operation='verify_' + phase, phase=phase,
                          turn_id=client.last_turn_id, outcome='passed', **counts)

    def finish_help(self, client, result, refs):
        if self.finished:
            raise RuntimeError('Capture already finalized')
        self.finished = True
        self.capture.finish(directory=self.directory)
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        _save(self.directory / 'collection.json', collection)
        if not result or not result.get('cleanup_complete') or set(refs) != set(PHASES):
            raise ValueError('Incomplete help case lifecycle')
        bindings = verify_path(collection['observations'], self.roles, client.cid, client.last_turn_id)
        sources = [{'source_id': r['source_id']} for r in collection['sources']]
        claim = {'schema_version': 1, 'collection_scope': 'distributed',
                 'identities': {'conversation_id': client.cid},
                 'process_logs': {'complete': True, 'sources': sources, 'phases': PHASES,
                                  'phase_refs': {k:[v] for k,v in refs.items()}, 'errors': []},
                 'tool_routing': {'complete': True, 'sources': sources, 'mode': 'not_applicable',
                                  'reason': 'One verified director model reply without MCP or media execution',
                                  'agent_calls': 0, 'absence_asserted': True}}
        policy = {'schema_version': 1, 'log_phases': PHASES, 'expected_errors': [], 'agent_required': False}
        gate = evaluate_collected({'selector':self.selector, 'acceptance_policy':policy}, claim, collection)
        _save(self.directory / 'review.json', {'gate': gate, 'claim': claim, 'director_refs': bindings})
        result.update(acceptance=runner_claim(claim), passed=gate['status'] == 'passed')
