"""Prove the SQL-seeded director -> sandbox -> director path without a synthetic HTTP receipt."""
import hashlib
import json

from real_edit_acceptance import EditCapture, ID, runner_claim, sql_snapshot
from shared import db

SELECTOR = 'director_agent_custom_work_continuation'


def check_handoff(case, turns, jobs, snapshot):
    journal = case['_seed']
    journal.verify(case)
    ops = journal.state['operations']
    if (journal.blocked or [item['operation'] for item in ops] !=
            ['create_fixture', 'prepare_workspace', 'handoff_seed', 'enqueue_user']
            or any(item['state'] != 'received' for item in ops)):
        raise ValueError('Original sandbox seed sequence incomplete')
    cid, seed = case['cid'], case['tid']
    user = ops[3]['receipt']['turn_id']
    if (ops[2]['receipt'] != {'tid':seed, 'seed_released':True}
            or ops[3]['arguments']['cid'] != cid or ops[3]['arguments']['source'] != 'user'
            or snapshot['conversation_id'] != cid or [row['source'] for row in turns] != ['user','user','media']
            or [row['id'] for row in turns[:2]] != [seed,user] or len({r['id'] for r in turns}) != 3
            or [row['id'] for row in snapshot['turns']] != [r['id'] for r in turns]
            or any(not ID.fullmatch(r['id']) or r['status'] != 'completed' for r in turns)
            or any(r['conversation_id'] != cid or r['status'] != 'completed' for r in snapshot['turns'])
            or len(jobs) != 1 or len(snapshot['jobs']) != 1
            or any(r['turn_id'] != user or r['status'] != 'completed' or r['kind'] != 'agent_edit'
                   or r['id'] != jobs[0]['id'] for r in [*jobs,*snapshot['jobs']])):
        raise ValueError('Sandbox fixture is not bound to the original seed, user and callback')
    return user


class SeededEditCapture(EditCapture):
    policy = {'schema_version': 1, 'log_phases': ['submission', 'execution', 'delivery', 'cleanup', 'verification'],
              'expected_errors': [], 'agent_required': True}

    def record(self, case, turns, jobs):
        snapshot = sql_snapshot(case['cid'])
        user = check_handoff(case, turns, jobs, snapshot)
        journal = case['_seed']
        seed, submitted = journal.state['operations'][2:]
        with db.connect() as connection, connection.cursor() as cur:
            cur.execute('SELECT id,dedupe_key FROM turns FORCE INDEX(ix_turn_conversation) '
                        'WHERE conversation_id=%s AND owner_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 4',
                        (case['cid'], case['uid']))
            if [(r['id'],r['dedupe_key']) for r in cur.fetchall()] != [
                    (case['tid'],'real-material:' + case['tid']), (user,submitted['arguments']['dedupe_key']),
                    (turns[2]['id'],'media:' + jobs[0]['id'])]:
                raise ValueError('Unexpected fixture or callback identity')
            cur.execute('SELECT job_id,last_issue FROM sandbox_agent_jobs WHERE job_id=%s AND conversation_id=%s '
                        'AND is_deleted=0 LIMIT 2', (jobs[0]['id'],case['cid']))
            row, = cur.fetchall()
            self.issues = {row['job_id']:int((db.decode(row['last_issue']) or {}).get('issue_count',0))}
        # Keep the seed receipt visible. It never ran through DSH.
        snapshot['seed_receipt'] = snapshot['turns'].pop(0)
        snapshot['original_user'] = user
        snapshot['operation_hashes'] = [r['arguments_sha256'] for r in (seed,submitted)]
        self.snapshot = snapshot
        self.journal = journal
        self.record_phases(case['cid'], user, turns[2]['id'])

    def record_phases(self, cid, user, callback):
        self._emit(cid, 'case.seed', turn_id=user, phase='submission', outcome='completed', submit_count=1)
        # The callback belongs to the new media turn. Only the actual
        # turn.enqueued record relates its originating job to both turns.
        self._emit(cid, 'case.callback', turn_id=callback, origin_turn_id=user,
                   phase='delivery', outcome='completed', result_count=1)

    def admission(self, snapshot, observations, coverage, missing):
        if self.selector != SELECTOR or snapshot is not self.snapshot:
            raise ValueError('Incorrect seed acceptance scope')
        for role in ('dsh','media','gateway'):
            if not coverage[role]:
                missing.add('missing_' + role + '_process_logs')
        if coverage['api']:
            missing.add('unexpected_api_activity_during_sql_seed')
        user, callback = snapshot['turns']
        if not any(row['event'] == 'turn.enqueued' and row['identities'].get('turn_id') == callback['id']
                   and row['identities'].get('origin_turn_id') == user['id']
                   and row['identities'].get('job_id') == snapshot['jobs'][0]['id']
                   and self.roles.get(row['source_id']) == 'media' for row in observations):
            missing.add('missing_original_sandbox_callback')
        dispatch = [r for r in observations if r['event'] == 'mcp.end' and r.get('operation') == 'run_sandbox_task']
        if len(dispatch) != 1 or dispatch[0]['identities'].get('turn_id') != user['id']:
            missing.add('missing_unique_original_user_dispatch')

    def finish_flow(self, result):
        if (result.get('cleanup_complete') is not True or not self.journal.state['cleanup_complete']
                or result['conversation_id'] != self.snapshot['conversation_id']):
            raise ValueError('Original sandbox cleanup not complete')
        raw = (json.dumps(self.journal.state,ensure_ascii=False,sort_keys=True) + '\n').encode()
        with self.journal.path.open('rb') as src:
            if src.read(len(raw)+1) != raw:
                raise ValueError('Seed journal changed')
        self.snapshot['journal_sha256'] = hashlib.sha256(raw).hexdigest()
        self._emit(result['conversation_id'], 'case.cleanup', phase='cleanup', outcome='completed', result_count=1)
        report, claim = self.finish(self.snapshot, dict(business_passed=result['passed'],script_issue_counts=self.issues))
        result.update(acceptance=runner_claim(claim), passed=report['status']=='passed')
