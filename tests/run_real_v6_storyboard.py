"""Opt-in real gateway + isolated MySQL/CLI/objects; no response injection.

This is direct host-tool acceptance, not autonomous main-director selection.
Unknown/failed runs retain their own database and immutable objects. Never rerun
an unresolved request merely because this command failed.
"""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / 'tests', ROOT / 'dsh-worker', ROOT / 'experiments/video-agent'):
    sys.path.insert(0, str(folder))


class BoundedLog:
    def __init__(self, path):
        self.file = path.open('x', encoding='utf-8')
        self.total = 0
        self.limit = 1024 * 1024

    def write(self, text):
        raw = text.encode()
        remaining = max(0, self.limit - self.total)
        self.file.write(raw[:remaining].decode(errors='ignore'))
        self.total += len(raw)
        return len(text)

    def flush(self):
        self.file.flush()


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True,
                        help='New private directory below this worktree .data/source-migration')
    parser.add_argument('--allow-real-model', action='store_true',
                        help='At most 3 real model requests; never automatic retries')
    parser.add_argument('--resume-completed', action='store_true',
                        help='Reuse this owned run only when every original model request completed successfully')
    parser.add_argument('--case-id', default='v6_storyboard_real_gateway',
                        help='Distinct bounded case identity for an explicitly authorized repair regression')
    parser.add_argument('--replay-only', action='store_true',
                        help='Continuation must find an existing receipt before every model tool call')
    args = parser.parse_args()
    require(not args.replay_only or args.resume_completed, 'Replay-only requires an owned completed continuation')
    require(re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', args.case_id), 'Invalid case identity')
    output = args.output.resolve()
    require(output.is_relative_to(ROOT / '.data/source-migration'), 'Output must be owned migration data')
    previous = None
    if args.resume_completed:
        previous = json.loads((output / 'report.json').read_text())
        require(previous['cleanup'] == 'owned_database_and_objects_retained_no_retry', 'Run is not retained')
        require(re.fullmatch(r'xiaobai_claim_check_v6_real_[0-9a-f]{12}', previous['database']), 'Not an owned database')
        require(not list(output.glob('resumed-*-report.json')), 'Only one explicit completed-result continuation is allowed')
    else:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
    # Apply isolation before importing modules whose settings are captured at import.
    require(os.getenv('XIAOBAI_DB_HOST', '127.0.0.1') in {'127.0.0.1', 'localhost'}, 'Loopback SQL only')
    require(os.getenv('XIAOBAI_DB_PORT') == '13307', 'Dedicated isolated SQL port 13307 required')
    require(not os.getenv('XIAOBAI_BOS_BUCKET') and not os.getenv('XIAOBAI_S3_BUCKET'), 'Remote object stores forbidden')
    os.environ.update(XIAOBAI_DATA=str(output), XIAOBAI_REDIS_URL='',
                      XIAOBAI_LIBRARY_SYNC_ENABLED='0', XIAOBAI_LOG_LEVEL='INFO')
    (output / 'tmp').mkdir(exist_ok=True)
    os.environ['TMPDIR'] = str(output / 'tmp')
    from shared import db, storyboards, telemetry, library_paths, storyboard_transport
    from shared.errors import OperationError
    from shared.objects import ObjectStore
    from shared.runtime_config import value
    from tools import Tools
    from mcp import call_tool
    from storyboard import Runtime
    from core.loader import load_adapter_policy
    from scripts.real_machine_hooks import DirectToolEvidence
    import pymysql

    report = {'case': args.case_id, 'business_result': 'not_run',
              'acceptance': 'needs_review', 'mode': 'direct_tools', 'max_model_requests': 3,
              'scope': 'isolated_sql_cli_objects_with_real_remote_model',
              'missing_evidence': ['remote_gateway_internal_logs', 'autonomous_main_director_tool_selection'],
              'started_at': time.time(), 'steps': [], 'cleanup': 'not_started'}
    deadline = time.monotonic() + 1800
    attempt = 'resumed-' + str(time.time_ns()) if previous else ''
    log_path = output / (attempt + '-process.jsonl' if attempt else 'process.jsonl')
    log = BoundedLog(log_path)
    report['process_log'] = log_path.name
    if previous:
        report['previous_report'] = 'report.json'
    admin = None
    cid = tid = lease = None
    name = previous['database'] if previous else 'xiaobai_claim_check_v6_real_' + db.ident()[:12]
    created = False
    try:
        configuration = storyboard_transport.settings()
        report['model'] = configuration[0]
        report['endpoint_origin'] = configuration[1].hostname
        report['configuration'] = {key: value(key) for key in (
            'STORYBOARD_REQUEST_LIMIT', 'STORYBOARD_STEP_SECONDS', 'STORYBOARD_OUTPUT_TOKENS',
            'STORYBOARD_TOKEN_BUDGET', 'STORYBOARD_EXECUTION_SECONDS', 'DSH_MODEL_REQUEST_LIMIT')}
        report['git_commit'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
        report['source_hashes'] = {file: hashlib.sha256((ROOT / file).read_bytes()).hexdigest() for file in (
            'dsh-worker/storyboard.py', 'dsh-worker/tools.py', 'shared/storyboards.py',
            'shared/storyboard_transport.py', 'shared/director_model_requests.py',
            'experiments/video-agent/core/storyboard_director.py',
            'experiments/video-agent/core/orchestrator.py', 'tests/run_real_v6_storyboard.py')}
        if not args.allow_real_model:
            report['configuration_ready'] = True
            return 0
        require(value('STORYBOARD_REQUEST_LIMIT') >= 3, 'Original task budget must admit bounded case')
        admin = pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST', '127.0.0.1'), port=13307,
                                user='root', password=os.environ['MYSQL_ROOT_PASSWORD'], autocommit=True)
        os.environ.update(XIAOBAI_DB_NAME=name, XIAOBAI_DB_USER='root',
                          XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'])
        if not previous:
            with admin.cursor() as cur:
                cur.execute('CREATE DATABASE `' + name + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created = True
        report['database'] = name
        if not previous:
            with db.connect(autocommit=True) as connection, connection.cursor() as cur:
                for filename in ('shared/schema.sql', 'shared/material_schema.sql'):
                    for statement in (ROOT / filename).read_text().split(';'):
                        if statement.strip():
                            cur.execute(statement)
            uid, cid, tid, lease = [db.ident() for _ in range(4)]
        else:
            cid, tid = (previous['identities'][key] for key in ('conversation_id','turn_id'))
            with db.tx() as cur:
                cur.execute('SELECT owner_id,lease FROM conversations WHERE id=%s AND director_turn_id=%s', (cid,tid))
                row = cur.fetchone()
                require(row is not None, 'Original conversation missing')
                uid, lease = row['owner_id'], row['lease']
                cur.execute('SELECT state,error_code FROM director_model_requests WHERE input_id=%s LIMIT 4', (tid,))
                requests = cur.fetchall()
                require(0 < len(requests) <= 3 and all(r['state']=='completed' and not r['error_code'] for r in requests),
                        'Unresolved or failed original request: resume forbidden')
        report['identities'] = {'conversation_id': cid, 'turn_id': tid}
        if not previous:
            with db.tx() as cur:
                cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')", (uid, 'v6-real-' + uid))
                cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,lease,lease_until,director_turn_id) "
                            "VALUES(%s,%s,'V6 isolated real model',%s,'{}',%s,NOW(6)+INTERVAL 1 HOUR,%s)", (cid,uid,cid,lease,tid))
                cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) "
                            "VALUES(%s,%s,%s,%s,'user','{}','running',%s,UNIX_TIMESTAMP(NOW(6))*1000)", (tid,cid,uid,tid,tid))
        templates = output / 'templates'
        for filename, content in {'shared_assets/styles.json': {'styles': []},
            'shared_assets/subtitles.json': {'styles': []}, 'shared_assets/audio_sfx.json': {'items': []},
            'shared_assets/editing_presets.json': {'presets': []},
            'platform/model_adapter_policy.json': load_adapter_policy()}.items():
            path = templates / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(content))
        store = ObjectStore()
        count = 0

        def tool():
            nonlocal count
            count += 1
            root = output / 'workspaces' / (attempt + str(count)) / cid
            root.mkdir(parents=True)
            def check():
                from shared.errors import Cancelled
                if time.monotonic() >= deadline:
                    raise Cancelled('Owned acceptance reached its 1800 second wall-clock limit')
            return Tools({'id': cid, 'lease': lease}, {'id': tid}, root, store=store, check=check)

        def snapshot():
            with db.tx() as cur:
                cur.execute('SELECT workspace FROM conversations WHERE id=%s', (cid,))
                return db.decode(cur.fetchone()['workspace'])

        def artifact(task):
            with db.tx() as cur:
                row = storyboards.read(cur, cid, task['task_id'])
                if row['revision'] != task['revision']:
                    cur.execute('SELECT result_ref FROM storyboard_operations WHERE task_id=%s AND revision=%s '
                                "AND conversation_id=%s AND state='completed'", (task['task_id'],task['revision'],cid))
                    original = cur.fetchone()
                    require(original and original['result_ref'], 'Historical original result missing')
                else:
                    original = None
            if original:
                session = Runtime(tool()).get(original['result_ref'])
                require(session['task_id'] == task['task_id'] and session['revision'] == task['revision'],
                        'Historical artifact identity mismatch')
                return session['artifact']
            return Runtime(tool()).artifact(row)

        def state(rid, label):
            dest = output / (attempt + label)
            store.hydrate(snapshot(), dest, portable=True)
            return json.loads((dest / 'runs' / rid / 'run_state.json').read_text())

        def exact_injection(expected, actual):
            require(actual['staging_bible'] == expected['staging_bible'], 'Staging bible changed in injection')
            require([s['shot_id'] for s in actual['video_shots']] ==
                    [s['shot_id'] for s in expected['script_shots']], 'Shot set or order changed')
            measured = 0
            for wanted, found in zip(expected['script_shots'], actual['video_shots']):
                for field in ('blocking', 'beats'):
                    if field in wanted:
                        require(found.get(field) == wanted[field], 'Storyboard field changed: ' + field)
                        measured += 1
                require(found['visual_summary'] == wanted['visual_action'] and
                        found['shot_spec']['motion_and_camera'] == wanted['visual_action'],
                        'Creative action changed in compiler field mapping')
                measured += 2
            require(measured > 0, 'No exact creative fields observed')
            return measured

        with redirect_stdout(log), redirect_stderr(log), library_paths.bound(templates):
            telemetry.configure()
            for handler in telemetry.log.handlers:
                if isinstance(handler, logging.StreamHandler):
                    handler.setStream(log)
            with DirectToolEvidence(report['case'], report['identities'], stream=log) as evidence:
                def invoke(name, arguments):
                    actual_failure = {}
                    if args.replay_only and name == 'director_storyboard_a2a' and arguments.get('action') != 'get':
                        prepared = storyboards.prepare(cid, tid, lease, arguments)
                        require(prepared.get('prior') and prepared['prior']['state'] == 'completed',
                                'Replay-only refuses any new model operation')
                    def summarize(result):
                        if '__mcp_error__' in result:
                            failure = result['__mcp_error__']
                            require(all(field in failure for field in ('code','phase','retryable','side_effect_state')),
                                    'Structured failure fields missing')
                            report['tool_failure'] = failure
                            actual_failure.update(error_code=failure['code'], error_phase=failure['phase'],
                                                  side_effect_state=failure['side_effect_state'], reason=failure['message'])
                            raise RuntimeError('Actual tool failed: ' + failure['code'])
                        report['steps'].append({'name': name, 'action': arguments.get('action'),
                                                'revision': result.get('revision')})
                        return {'result_category': result.get('a2a_state', 'plan'),
                                'result_revision': result.get('revision', 0), 'result_count': 1}
                    return evidence.call(name, lambda: call_tool(tool(), {'name':name, 'arguments':arguments}),
                                         summarize, failure=lambda error:actual_failure)

                create = {'action':'create', 'brief': '雨后的小书店：两位成年店员整理书籍，'
                          '一位发现夹在书里的车票，另一位把车票放回书中。只需两个镜头，'
                          '每镜5秒，无对白、无字幕、无需原视频。空间左右关系保持一致。'
                          '人物外形、名字、机位均可自行确定，请直接给完整分镜。',
                          'context': {'topic':'雨后书店', 'has_source_clips':False}}
                task = invoke('director_storyboard_a2a', create)
                require(invoke('director_storyboard_a2a', create) == task, 'Create replay changed original result')
                if task['a2a_state'] == 'input-required':
                    task = invoke('director_storyboard_a2a', {'action':'reply', 'task_id':task['task_id'],
                        'expected_revision':task['revision'], 'message':'两位成年店员，左侧书架右侧窗，'
                        '所有未指定创作细节由你确定；总计两个5秒镜头，无对白无字幕，直接完成。'})
                require(task['a2a_state'] == 'completed', 'Clarification not complete within one allowed reply')
                first_task = task.copy()
                first_artifact = artifact(task)
                require(len(first_artifact['script_shots']) == 2, 'Initial two-shot brief not fulfilled')
                init = {'blueprint':'free_create', 'topic':'雨后书店',
                        'storyboard_task_id':task['task_id'], 'storyboard_revision':task['revision']}
                plan = invoke('plan_init', init)
                rid = plan.get('run_id') or plan['view']['run_id']
                first_state = state(rid, 'verified-initial')
                matched = exact_injection(first_artifact, first_state)
                revised_args = {'action':'revise', 'task_id':task['task_id'], 'expected_revision':task['revision'],
                    'message':'整批改为仅一个5秒镜头，编号为ticket_closeup：车票从书页间滑落，'
                    '一只手将它拾起放回书中。删除其他镜头，保持原空间轴线，无对白、无字幕。直接完成。'}
                task = invoke('director_storyboard_a2a', revised_args)
                require(task['a2a_state'] == 'completed', 'Revision requires further model step; case budget stops')
                require(invoke('director_storyboard_a2a', revised_args) == task, 'Revise replay changed result')
                second_artifact = artifact(task)
                replacement = {'run_id':rid, 'stage':'script', 'payload':{},
                               'storyboard_task_id':task['task_id'], 'storyboard_revision':task['revision']}
                replaced = invoke('plan_patch', replacement)
                published = snapshot()
                require(invoke('plan_patch', replacement) == replaced and snapshot() == published,
                        'Replacement replay republished workspace')
                second_state = state(rid, 'verified-replacement')
                matched += exact_injection(second_artifact, second_state)
                require([s['shot_id'] for s in second_state['video_shots']] == ['ticket_closeup'], 'Revision request not fulfilled')
                history = list((output / (attempt + 'verified-replacement') / 'runs' / rid / 'history/storyboard').iterdir())
                require(len(history) == 1 and second_state['storyboard_history']['count'] == 1, 'Replacement archived twice')
                archive = json.loads(history[0].read_text())
                require(archive['video_shots'] == first_state['video_shots'], 'Original complete shots lost')

                def dedicated():
                    names = [call['name'] for call in evidence.calls]
                    require(set(names) == {'director_storyboard_a2a','plan_init','plan_patch'}, 'Unexpected tool route')
                    return {'matched_count':matched, 'resource_count':len(names)}
                evidence.assertion('dedicated_tools_first', dedicated)

                def original():
                    with db.tx() as cur:
                        cur.execute('SELECT revision,state,model_request_id,response_ref,result_ref FROM storyboard_operations '
                                    'WHERE task_id=%s ORDER BY revision LIMIT 4', (task['task_id'],))
                        operations = cur.fetchall()
                        cur.execute('SELECT request_id,state,provider_request_id,error_code FROM director_model_requests '
                                    'WHERE input_id=%s ORDER BY id LIMIT 4', (tid,))
                        requests = cur.fetchall()
                    require(2 <= len(requests) <= 3 and len(operations) == len(requests), 'Original request budget mismatch')
                    require({r['request_id'] for r in requests} == {r['model_request_id'] for r in operations}, 'Request identities diverged')
                    require(all(r['state'] == 'completed' and not r['error_code'] for r in requests), 'Model request incomplete')
                    require(all(r['state'] == 'completed' and r['response_ref'] and r['result_ref'] for r in operations), 'Original checkpoint missing')
                    require(first_task['task_id'] == task['task_id'], 'Revision changed task identity')
                    report['original_requests'] = requests
                    report['operations'] = operations
                    return {'submit_count':len(requests), 'result_revision':task['revision']}
                evidence.assertion('original_identity_preserved', original)

                def no_duplicate():
                    with db.tx() as cur:
                        cur.execute('SELECT request_count,reserved_tokens,reserved_seconds FROM storyboard_tasks WHERE task_id=%s', (task['task_id'],))
                        budget = cur.fetchone()
                        cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (cid,))
                        require(cur.fetchone() is None, 'Unexpected paid media job')
                    require(budget['request_count'] == len(report['original_requests']), 'Replay consumed task budget')
                    require(budget['reserved_tokens'] <= value('STORYBOARD_TOKEN_BUDGET') and
                            budget['reserved_seconds'] <= value('STORYBOARD_EXECUTION_SECONDS'), 'Original budget exceeded')
                    report['budget'] = budget
                    return {'submit_count':budget['request_count'], 'resource_count':len(history)}
                evidence.assertion('no_duplicate_side_effects', no_duplicate)
                report['business_result'] = 'passed'
    except Exception as error:
        report['business_result'] = 'failed'
        report['error_type'] = type(error).__name__
        from shared.errors import safe_reason
        report['reason'] = safe_reason(str(error))
        if isinstance(error, OperationError):
            report['failure'] = error.failure.public()
    finally:
        if created:
            with db.tx() as cur:
                cur.execute('SELECT request_id,state,provider_request_id,error_code FROM director_model_requests '
                            'WHERE input_id=%s ORDER BY id LIMIT 4', (tid,))
                report['final_requests'] = cur.fetchall()
            if report['business_result'] == 'passed':
                with admin.cursor() as cur:
                    cur.execute('DROP DATABASE `' + name + '`')
                report['cleanup'] = 'owned_database_removed_objects_retained_as_evidence'
            else:
                report['cleanup'] = 'owned_database_and_objects_retained_no_retry'
        if admin:
            admin.close()
        log.flush()
        report['log_bytes'] = log.total
        report['log_complete'] = log.total <= log.limit
        log.file.close()
        from scripts.real_machine_acceptance import ProcessCollector
        collector = ProcessCollector()
        collector.add_source('process_output')
        with log_path.open('rb') as stream:
            while chunk := stream.read(65536):
                collector.feed('process_output', chunk)
        collector.finish_source('process_output', report['log_complete'])
        collection = collector.report()
        errors = [item for item in collection['observations'] if item['signals']]
        report['local_process_review'] = {'sources':collection['sources'], 'missing':collection['missing'],
            'error_observations':errors, 'observation_count':len(collection['observations'])}
        if errors and report['business_result'] == 'passed':
            report['process_result'] = 'failed'
        else:
            report['process_result'] = 'needs_review' if collection['missing'] else report['business_result']
        report['elapsed_seconds'] = round(time.time() - report['started_at'], 3)
        report['acceptance'] = 'failed' if 'failed' in (report['business_result'],report['process_result']) else 'needs_review'
        report_path = output / (attempt + '-report.json' if attempt else 'report.json')
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n')
        print(json.dumps({'business_result':report['business_result'], 'acceptance':report['acceptance'],
                          'report':str(report_path)}, ensure_ascii=False))
    return 0 if report['business_result'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
