"""Bounded observation of isolated migration, export, snapshot and admission runs."""
from collections import Counter
import os
import inspect
import json
import hashlib
from pathlib import Path
import re
import sys
import threading
import unittest
import uuid

from shared import telemetry
from scripts.real_machine_acceptance import ProcessCollector
from background_faults import CASES
from request_case_capture import wait_for_shutdown
from sql_case_capture import Profile, emit, outcome

CLOSURE_PATHS = {
    'test_changed_receipt_or_active_parent_refuses_entire_batch': ['refused'] * 3,
    'test_closure_releases_only_inflight_preserves_history_and_is_idempotent': ['closed', 'already_closed'],
    'test_late_receipt_keeps_closure_and_replay_never_calls_supplier': ['fresh', 'refused', 'expired_unknown', 'expired_unknown'],
    'test_snapshot_restore_preserves_original_evidence_and_access_paths': ['closed'],
}
REVIEWED = {
    "check_provider_closure": "ProviderClosure",
    "check_material_exports": "ExportSQL",
    "check_material_export_delivery": "DeliverySQL",
    "check_v4_migration": "V4Migration",
    "check_admission_audit": "AdmissionAudit",
    "check_gateway_lifecycle": "GatewayLifecycle",
    "check_director_model_lifecycle": "DirectorModelLifecycle",
    "check_external_reconciliation": "ExternalReconciliation",
    "check_external_http_deadlines": "ExternalHTTPDeadlines",
    "check_sql_bounds_migration": "BoundsDDL",
    "check_provider_domains": "ProviderDomains",
    "check_sandbox_reconciliation": "SandboxReconciliation",
    "check_sandbox_create": "SandboxCreate",
    "check_gateway_transport": "GatewayTransport",
    "check_director_model_relay": "DirectorModelRelay",
    "check_activity_refresh": "ActivityRefresh"
}
RESTORES = {
    'test_snapshot_restore_preserves_original_evidence_and_access_paths': 'closure_restore',
    'test_restored_protocol_reader_is_bound_to_empty_target_not_source_database': 'v4_reader',
    'test_backup_restores_exact_v3_business_data_and_triggers': 'v4_restore',
    'test_migration_reentry_and_backup_restore_keep_original_rows': 'export_restore',
}
READERS = 'test_runtime_dml_account_reads_actual_triggers_without_ddl_privileges'
SUPERVISORS = {
    'test_supervisor_crash_stops_child_then_expiry_allows_next_owner':
        'from threading import Event; from shared import material_exports as e,material_export_worker as w; w.execute(e.claim(),Event())',
    'test_parent_exit_kills_upload_child_and_reconciles_original_multipart':
        'from threading import Event; from shared import material_export_delivery as d,material_export_delivery_worker as w; w.execute(d.claim(),Event())',
    'test_concurrent_admission_and_worker_claims_release_for_next_batch':
        'import json; from shared import material_exports as e; j=e.claim(); print(json.dumps({"id":j["id"],"lease":j["lease"]}) if j else "null")',
}
WORKERS = {'shared.material_export_worker': 'pack', 'shared.material_export_delivery_worker': 'deliver'}
HTTP = {
    'test_owner_isolation_pagination_head_range_and_http_idempotency': [202,202,307,307,416,404,404,404,200],
    'test_real_http_multipart_verify_cleanup_and_direct_links': [200,302,302,200,200,404,404],
    'test_cleanup_between_authorization_and_open_redirects_once': [302],
    'test_http_progress_race_returns_200_and_sse_delivers_terminal': [200,200],
    'test_http_contender_returns_pending_without_sql_and_recovers': [202,200],
    'test_sse_handshake_contention_is_finite_without_reservation': [200],
    'test_admitted_sse_exposes_exact_dependency_failure_and_closes': [200],
    'test_abandoned_refresh_lock_expires_and_owner_is_rechecked': [202,200],
    'test_dependency_failure_keeps_backoff_and_never_reads_sql': [503],
    'test_state_dependency_failures_preserve_specific_public_reason': [503,503,503],
    'test_session_dependency_failure_is_distinct_from_login_expiry': [503,200],
    'test_logout_does_not_claim_success_if_revocation_cache_write_fails': [503,200,401],
}


NATIVE = 'test_native_cluster_and_existing_live_lifecycle'


def native_child(args, ports):
    if (len(args) == 9 and args[:7] == [sys.executable,'-m','tests.owned_api','api.main:app','--host','127.0.0.1','--port']
            and args[7].isdigit() and args[-1] == '--no-access-log'):
        return 'api'
    if (len(args) == 19 and args[:4] == ['/usr/bin/redis-server','--bind','127.0.0.1','--port']
            and args[4].isdigit() and 20000 <= int(args[4]) < 40000 and args[4] not in ports
            and args[5:10] == ['--cluster-enabled','yes','--cluster-config-file','nodes.conf','--dir']
            and args[11:] == ['--save','','--appendonly','no','--maxmemory','8mb','--maxmemory-policy','allkeys-lru']
            and Path(args[10]).name == args[4] and Path(args[10]).parent.name.startswith('native-redis-cluster-')):
        ports.append(args[4])
        return 'redis'
    if len(ports) == 3 and args == ['/usr/bin/redis-cli','--cluster','create',
                                     *['127.0.0.1:' + port for port in ports],
                                     '--cluster-replicas','0','--cluster-yes']:
        return 'cluster'
    return None


def native_complete(profile):
    if any(profile.operations[name] != 1 for name in ('check_live_state','check_redis_cluster','check_multi_api')):
        return False
    if (not __debug__ or profile.external != 6 or len({child.pid for _,child in profile.children}) != 6
            or [role for role, _ in profile.children] != ['redis','redis','redis','cluster','api','api']
            or any(child.returncode not in ((0,-15) if role == 'api' else (0,)) for role, child in profile.children)):
        return False
    if profile.statuses[:12] != [200,200,200,503,200,200,200,200,200,200,200,401]:
        return False
    network = profile.statuses[12:]
    return (10 <= len(network) <= 29 and network[:9] == [200,200,200,200,200,200,429,202,200]
            and network[-1] == 200 and all(code in (429,503) for code in network[9:-1])
            and profile.http == 12 and 0 < profile.statements <= 100000)


def signal(message):
    collector = ProcessCollector()
    collector.add_source('process_output')
    collector.feed('process_output', (message + '\n').encode())
    collector.finish_source('process_output')
    if not collector.missing and len(collector.observations) == 1 and collector.observations[0]['signals']:
        return collector.observations[0]
    return None


class FaultObserver:
    """Attach invocation context to the exact native event in this isolated process.

    Preserve all original fields. The independent collector scans the emitted
    record, including its actual outcome, reason, exception type and HTTP status.
    """
    def __init__(self, scope, specs):
        self.scope = scope
        self.specs = specs
        self.rows = []
        self.lock = threading.Lock()
        self.invalid = False
        self.started = set()
        self.transport_ids = []
        self.models = set()
        self.sandbox_events = []

    def filter(self, record):
        with self.lock:
            raw = record.getMessage()
            if len(raw) > 65536:
                self.invalid = True
                return True
            try:
                data = json.loads(raw)
            except ValueError:
                self.invalid = True
                return True
            if not isinstance(data, dict) or len(self.rows) >= len(self.specs):
                return True
            key = (data.get('job_id'), data.get('call_id'), data.get('phase'))
            if data.get('event') == 'material.export.stage' and data.get('outcome') == 'started':
                if len(self.started) >= 64 or not all(isinstance(v,str) and v for v in key) or key in self.started:
                    self.invalid = True
                else:
                    self.started.add(key)
                return True
            event, code, phase, fields = self.specs[len(self.rows)]
            if event != data.get('event') or any(k not in data or data[k] != v or type(data[k]) is not type(v)
                                                  for k, v in fields.items()):
                return True
            if (data.get('error') or (data.get('exit_code') and 'exit_code' not in fields) or data.get('isError')
                    or data.get('level') in ('CRITICAL','FATAL')
                    or data.get('error_type') and 'error_type' not in fields):
                self.invalid = True
                return True
            if event in {'model.http.end','model.http.stream_error','director.upstream_failure',
                         'sandbox.model_upstream','sandbox.model_transport_failed','sandbox.model_stream_failed'}:
                request = data.get('model_request_id')
                if not isinstance(request, str) or not request:
                    self.invalid = True
                    return True
                self.transport_ids.append(request)
            if event.endswith('.model_result'):
                request = data.get('model_request_id')
                if (not isinstance(request, str) or not request or request in self.models
                        or event == 'sandbox.model_result' and not (data.get('job_id') and data.get('execution_id'))
                        or event == 'director.model_result' and not data.get('turn_id')):
                    self.invalid = True
                    return True
                self.models.add(request)
            if event == 'material.export.stage' and key not in self.started:
                self.invalid = True
                return True
            if event == 'admission.audit.failed' and not data.get('reason'):
                self.invalid = True
                return True
            additions = dict(**self.scope, error_code=code, error_phase=phase,
                             injection_point=self.scope['case'], failed_count=1)
            if 'reason' not in data or 'reason' in fields and fields['reason'] is None:
                additions['reason'] = data.get('error_type') or code
            nulls = {k for k in fields if fields[k] is None and k in additions}
            if (not signal(raw) or any(k.startswith('original_') for k in data)
                    or any(k in data and k not in nulls and (data[k] != v or type(data[k]) is not type(v))
                           for k,v in additions.items())):
                self.invalid = True
                return True
            enriched = dict(data, **additions)
            enriched['original_record_sha256'] = hashlib.sha256(raw.encode()).hexdigest()
            enriched['original_null_fields'] = sorted(nulls)
            enriched['original_missing_fields'] = sorted(additions.keys() - data.keys())
            message = telemetry.packed(enriched)
            row = signal(message)
            if not row or not row['reason']:
                self.invalid = True
                return True
            if event.startswith('sandbox.') or event == 'job.result.prepared':
                self.sandbox_events.append((event,data.get('job_id'),data.get('allocation_token'),data.get('allocation_id')))
            self.rows.append(row)
            record.msg = message
        return True

    def complete(self):
        return not self.invalid and len(self.rows) == len(self.specs)

    def errors(self, recovery):
        if not self.complete():
            raise AssertionError('Injected event sequence was not observed')
        return [dict(code=row['error_code'], phase=row['error_phase'], count=1,
                     reason=row['reason'], data=row['data'], injection_point=self.scope['case'],
                     recovery_asserted=True, observation_refs=[row['sha256']], recovery_refs=[recovery])
                for row in self.rows]


class BackgroundProfile(Profile):
    def __init__(self, method):
        super().__init__(method)
        self.selector = method.__name__
        self.children = []
        self.ports = []
        self.spawned = []
        self.statuses = []
        self.http = 0
        self.admin_ops = []
        self.closure_path = []
        self.operations = Counter()
        self.scopes = set()
        self.terminated = set()

    def statement(self, connection, query):
        if connection is not None and connection is getattr(self.owner, 'admin', None):
            target = RESTORES.get(self.selector)
            if target:
                length = 8 if target == 'export_restore' else 10
                pattern = rf'CREATE DATABASE `(xiaobai_claim_check_{target}_[a-f0-9]{{{length}}})` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci'
                created = re.fullmatch(pattern, query)
                if created and not self.restore:
                    self.restore = created[1].encode()
                    return
                if self.restore and not self.restore_closed and query == f'DROP DATABASE `{self.restore.decode()}`':
                    self.restore_closed = True
                    return
            if self.selector in (READERS, 'test_restored_protocol_reader_is_bound_to_empty_target_not_source_database'):
                allowed = ("CREATE USER %s@'%%' IDENTIFIED BY %s", f"GRANT SELECT,INSERT,UPDATE,DELETE ON `{self.owner.name}`.* TO %s@'%%'",
                           f'DROP TRIGGER `{self.owner.name}`.queue_usage_turns_insert', "DROP USER IF EXISTS %s@'%%'")
                if query in allowed and len(self.admin_ops) < 4:
                    self.admin_ops.append(allowed.index(query))
                    return
        database = getattr(connection, 'db', None)
        if isinstance(database, str):
            database = database.encode()
        if self.restore and not self.restore_closed and database == self.restore:
            self.restore_statements += 1
            return
        super().statement(connection, query)

    def child(self, frame):
        args = frame.f_locals.get('args')
        if not isinstance(args, list) or len(self.children) >= 12:
            return
        if self.selector == NATIVE:
            role = native_child(args, self.ports)
            if not role:
                return
        elif (len(args) == 5 and args[:2] == [sys.executable, '-m'] and args[2] in WORKERS
                and args[4] == str(os.getpid()) and Path(args[3]).resolve().parent == self.owner.folder / 'material-exports'):
            role = WORKERS[args[2]]
        elif self.selector == 'test_two_os_processes_share_global_capacity':
            env = frame.f_locals.get('env') or {}
            digest = '92f1e6a3144efa44f4a605027728b37f849f5d9135e08ef7ddd41e5431780f15'
            if (len(args) != 4 or args[:2] != [sys.executable,'-c'] or not isinstance(args[2], str)
                    or hashlib.sha256(args[2].encode()).hexdigest() != digest
                    or env.get('XIAOBAI_DSH_MODEL_INFLIGHT_LIMIT') != '1'
                    or env.get('XIAOBAI_DB_NAME') != self.owner.name or args[3] not in self.scopes):
                return
            self.scopes.remove(args[3])
            role = 'reserve'
        elif self.selector in SUPERVISORS and args == [sys.executable, '-c', SUPERVISORS[self.selector]]:
            role = 'claim' if self.selector.startswith('test_concurrent_') else 'supervisor'
        else:
            return
        self.children.append((role, frame.f_locals['self']))

    def __call__(self, frame, event, arg):
        super().__call__(frame, event, arg)
        if not self.active or event not in ('call', 'return'):
            return
        module, name = frame.f_globals.get('__name__'), frame.f_code.co_name
        if self.selector in CLOSURE_PATHS and event == 'return':
            step = None
            if module == 'scripts.close_unknown_provider_requests' and name == 'apply':
                step = 'refused'
                if arg is not None:
                    if arg['operation_id'] != frame.f_locals['plan']['operation_id']:
                        self.foreign = True
                    step = {(1, 0): 'closed', (0, 1): 'already_closed'}.get(
                        (arg['closed'], arg['already_closed']), 'invalid')
            if module == 'shared.direct_execution' and name == 'intent':
                step = 'fresh' if getattr(arg, 'fresh', False) else getattr(arg, 'state', 'unverified')
            if step:
                if len(self.closure_path) >= 4:
                    self.foreign = True
                else:
                    self.closure_path.append(step)
                self.operations['closure.' + name] += 1
        if event == 'call' and frame.f_code is self.method:
            db_name = getattr(self.owner, 'name', '')
            if db_name == os.getenv('XIAOBAI_DB_NAME') and re.fullmatch('xiaobai_claim_check_provider_delete_[a-f0-9]{10}', db_name):
                self.database = db_name.encode()
        if (event == 'return' and name == 'scope' and frame.f_locals.get('self') is self.owner
                and self.selector == 'test_two_os_processes_share_global_capacity' and len(self.scopes) < 2):
            self.scopes.add(json.dumps(arg))
        if module == 'httpx._client' and name == 'send':
            if event == 'call' and not frame.f_code.co_flags & inspect.CO_COROUTINE:
                self.http += 1
            elif event == 'return' and type(getattr(arg, 'status_code', None)) is int and len(self.statuses) < 44:
                self.statuses.append(arg.status_code)
        if event == 'call' and name == 'main' and module in ('check_live_state','check_redis_cluster','check_multi_api'):
            self.operations[module] += 1
        if event != 'call':
            return
        if module == 'shared.process' and name == 'kill_group':
            child = frame.f_locals.get('process')
            if child and any(child is proc for _,proc in self.children):
                self.terminated.add(child.pid)
        if module == 'subprocess' and name == '_execute_child':
            self.child(frame)
        if module == 'multiprocessing.process' and name == 'start' and len(self.spawned) < 7:
            process = frame.f_locals['self']
            self.spawned.append((getattr(process._target, '__name__', ''), process))
        if module in WORKERS and name == 'execute':
            self.operations[WORKERS[module]] += 1
        if module in ('shared.live_state', 'shared.admission_audit', 'shared.material_exports',
                      'shared.material_export_delivery', 'shared.v4_schema', 'scripts.migrate_v4',
                      'shared.maintenance', 'shared.admission_audit_schema', 'shared.admission'):
            self.operations[module] += 1

    def verified_faults(self, observer):
        return observer.complete()

    def complete(self):
        if (not self.database or self.foreign or self.active or self.methods != 1
                or self.tools or not 0 < self.assertions <= 100000):
            return False
        if self.selector in CLOSURE_PATHS and self.closure_path != CLOSURE_PATHS[self.selector]:
            return False
        if self.selector in RESTORES:
            if not self.restore_closed or not self.restore or not 0 < self.restore_statements <= 100000:
                return False
        elif self.restore:
            return False
        expected = [0,1,2,3] if self.selector == READERS else [2] if RESTORES.get(self.selector) == 'v4_reader' else []
        if self.admin_ops != expected:
            return False
        if self.selector == 'test_process_exit_releases_session_lock_and_other_instance_recovers':
            if len(self.spawned) != 1 or self.spawned[0][0] != 'abandoned_claim' or self.spawned[0][1].exitcode != -9:
                return False
        elif self.spawned:
            return False
        if self.selector == NATIVE:
            return native_complete(self)
        if self.http != len(self.statuses) or self.statuses != HTTP.get(self.selector, []):
            return False
        children = Counter(role for role, _ in self.children)
        wanted = Counter({role: self.operations[role] for role in ('pack','deliver')})
        if self.selector == 'test_blocked_read_cancel_kills_child_and_releases_capacity':
            if children != Counter(pack=1):
                return False
        if self.selector in SUPERVISORS:
            wanted.update({'claim':4} if self.selector.startswith('test_concurrent_') else {'supervisor':1})
        if self.selector == 'test_two_os_processes_share_global_capacity':
            wanted.update({'reserve':2})
            if self.scopes or len({p.pid for _,p in self.children}) != 2:
                return False
        if children != wanted or self.external != len(self.children):
            return False
        for role, child in self.children:
            expected_exit = -9 if role == 'supervisor' else 0
            if self.selector == 'test_blocked_read_cancel_kills_child_and_releases_capacity':
                if self.terminated != {child.pid}:
                    return False
                expected_exit = -15
            if not child.pid or child.returncode != expected_exit:
                return False
        if self.selector == 'test_diagnostic_log_redacts_credentials_and_bounds_text':
            return self.statements == 0 and self.operations['shared.admission_audit'] > 0
        if self.selector == 'test_no_maintenance_authority_cannot_migrate':
            return self.statements == 0 and self.operations['scripts.migrate_v4'] > 0
        if self.selector in ('test_expired_lock_cannot_overwrite_or_release_successor',
                             'test_competing_reader_does_not_bypass_cache_fill_lock',
                             'test_hot_contenders_keep_one_sql_loader'):
            return self.statements == 0 and self.operations['shared.live_state'] > 0
        return 0 < self.statements <= 100000


def install(cls):
    source = Path(sys.modules[cls.__module__].__file__).resolve()
    if (source.parent != Path(__file__).resolve().parent or REVIEWED.get(source.stem) != cls.__name__
            or not issubclass(cls, unittest.TestCase) or cls.run != unittest.TestCase.run):
        raise ValueError('Unreviewed background fixture')
    original = cls.run
    setup = cls.setUp

    def prepare(self):
        # Verbose unittest prints a progress prefix without a newline.
        # Separate it from the first telemetry line before hashing raw bytes.
        sys.stderr.write('\n')
        sys.stderr.flush()
        setup(self)

    cls.setUp = prepare

    def run(self, result=None):
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            return original(self, result)
        selector = self._testMethodName
        if (source.stem == 'check_external_reconciliation'
                and selector == 'test_wrong_nested_terminal_cannot_close_original'):
            return original(self,result)  # Its dedicated DirectToolEvidence owns both attempts.
        if (source.stem == 'check_sandbox_reconciliation'
                and selector == 'test_duplicate_create_never_calls_provider_twice'):
            return original(self,result)
        if (source.stem == 'check_director_model_relay' and
                selector == 'test_installed_native_sdk_does_not_repeat_unknown_post'):
            return original(self,result)
        identity = dict(run_id=uuid.uuid4().hex)
        scope = dict(case=selector, **identity)
        profile = BackgroundProfile
        if source.stem in ('check_external_reconciliation','check_external_http_deadlines',
                           'check_provider_domains','check_sql_bounds_migration'):
            from external_case_capture import ExternalProfile
            profile = ExternalProfile
        if source.stem in ('check_sandbox_create','check_sandbox_reconciliation'):
            from sandbox_case_capture import SandboxProfile
            profile = SandboxProfile
        if source.stem in ('check_gateway_transport','check_director_model_relay'):
            from relay_case_capture import RelayProfile
            profile = RelayProfile
        proof = profile(getattr(self, selector))
        previous, count = outcome(result), result.testsRun
        with telemetry.bind(**scope):
            begin = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            observer = FaultObserver(scope, CASES.get(source.stem, {}).get(selector, []))
            telemetry.log.addFilter(observer)
            try:
                threading.setprofile(proof)
                sys.setprofile(proof)
                returned = original(self, result)
                intact = wait_for_shutdown() and sys.getprofile() is proof and threading.getprofile() is proof
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
                telemetry.log.removeFilter(observer)
            matches = intact and proof.verified_faults(observer) and proof.complete() and threading.active_count() == 1
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed' if matches else 'unverified',
                            result_count=proof.statements, matched_count=proof.assertions, operations=proof.operations,
                            observed_faults=len(observer.rows), restore_count=proof.restore_statements, admin_steps=proof.admin_ops,
                            external_count=proof.external, threads=threading.active_count(), foreign=proof.foreign,
                            request_sent=proof.http, statuses=proof.statuses, observed_agent_calls=proof.tools,
                            children=[[role, child.returncode] for role, child in proof.children],
                            process_exits=[p.exitcode for _,p in proof.spawned]))
            if not matches or outcome(result) != previous or result.testsRun != count + 1:
                return returned
            sources = [{'source_id':'process_output'}]
            logs = dict(complete=True, sources=sources, phases=['execution'],
                        phase_refs={'execution':[begin,end]}, errors=observer.errors(end))
            route = dict(complete=True, mode='not_applicable', agent_calls=proof.tools, sources=sources,
                         absence_asserted=True, reason='Isolated dependency checks without Agent execution')
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=identity, collection_scope='isolated_process',
                      process_logs=logs, tool_routing=route)))
        return returned

    cls.run = run
