"""Inspect only the exact local probes and owned loopback queries used by these fixtures."""
import os
from pathlib import Path
import re
import sys

from background_case_capture import BackgroundProfile

ARCHIVE = {'test_video_default_one_hour_is_persisted_and_expiry_never_releases_early',
           'test_original_identity_and_expiry_are_committed_before_remote_side_effect'}
NO_HOME = 'test_installed_cli_systemd_environment_without_home_reconciles_original_task'
CLI = {
    'test_query_error_string_cannot_prove_original_terminal_or_rejection',
    NO_HOME, 'test_installed_cli_terminal_string_error_is_logged_without_changing_outcome',
    'test_installed_cli_worker_poll_preserves_bounded_string_error_diagnostics',
    'test_query_ignores_inherited_operator_cli_configuration',
}
HOMES = 'test_concurrent_query_process_homes_are_private_and_removed'
BOUNDS = 'test_lookup_process_heartbeat_and_output_are_bounded'
CLAIM = 'test_process_exit_recovers_original_claim_without_submission'
POLICY = 'test_resource_policies_and_scope_identity_are_independent'
PROBES = {
    HOMES: [('home', ['-c','import json,os;print(json.dumps({"home":os.environ["HOME"]}))'])]*2,
    CLAIM: [('claim', ['-c',"import json; from shared.external_reconciliation import claim_provider; "
                      "r=claim_provider(); print(json.dumps({'token':r['reconcile_token'],'pk':r['pk_id']}))"])],
    BOUNDS: [('heartbeat', ['-u','-c','import time\nwhile True:\n print("heartbeat",flush=True)\n time.sleep(.05)']),
             ('limit', ['-c','import sys;sys.stdout.write("x"*300000)'])],
}
DOMAINS = 'test_multiprocess_global_and_domain_caps_are_atomic'
DDL = 'test_migration_requires_live_maintenance_authority'
VISION = {
    'test_responses_trickled_body_cannot_extend_total_deadline':['responses'],
    'test_chat_nonstream_trickle_cannot_extend_total_deadline':['chat'],
    'test_trickled_headers_are_interrupted_without_resubmission':['responses'],
    'test_complete_responses_and_chat_preserve_original_result':['responses','chat'],
}


class ExternalProfile(BackgroundProfile):
    def __init__(self, method):
        super().__init__(method)
        self.calls = []
        self.target = None
        self.homes = []
        self.domains = []

    def child(self, frame):
        args = frame.f_locals.get('args')
        env = frame.f_locals.get('env')
        index = len(self.children)
        if not isinstance(args,list) or index >= 2:
            return
        if self.selector in ARCHIVE:
            from shared.settings import DATA
            import json
            if len(args) != 5 or args[:3] != [sys.executable,'-m','shared.storyboard_storage']:
                return
            request = Path(args[3])
            folder = request.parent
            if (folder.parent != DATA or not folder.name.startswith('generation-input-')
                    or request.name != '.transfer-request.json' or request.is_symlink()
                    or Path(args[4]) != folder/'.transfer-response.json' or request.stat().st_size > 16384):
                return
            with request.open('rb') as fp:
                record = json.loads(fp.read(16385))
            if (record.get('generation_input') is not True or record.get('action') != 'put'
                    or record.get('path') != str(folder/'input.json') or record.get('parent_pid') != os.getpid()):
                return
            role = 'archive'
        elif self.selector in PROBES:
            probes = PROBES[self.selector]
            if index >= len(probes):
                return
            role, expected = probes[index]
            if args != [sys.executable,*expected]:
                return
        elif self.selector in CLI and self.target:
            base, task, calls = self.target
            role = 'nohome' if self.selector == NO_HOME and not index else 'lookup'
            settings = env if env is not None else os.environ
            if (not re.fullmatch('http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}/api',base)
                    or settings.get('UPDREAM_BASE_URL') != base or settings.get('UPDREAM_NO_TELEMETRY') != '1'
                    or args[:1] != ['updream'] or args[-3:] != ['task','get',task]
                    or role == 'nohome' and 'HOME' in settings):
                return
            expected = []
            if 'worker_poll' not in self.selector:
                from shared.runtime_config import value
                expected = ['--timeout-http', str(value('EXTERNAL_RECONCILE_REQUEST_SECONDS'))+'s']
            if args[1:-3] not in (expected, [*expected,'--project','1']):
                return
        else:
            return
        if role not in ('nohome','claim','archive'):
            from shared.external_reconciliation import DATA
            directory = Path((env or {}).get('HOME',''))
            if (directory.parent != DATA/'tmp' or not directory.name.startswith('provider-query-')
                    or not directory.is_dir() or directory in self.homes or directory.stat().st_mode & 0o077):
                return
            self.homes.append(directory)
        self.children.append((role,frame.f_locals['self']))

    def __call__(self, frame, event, arg):
        super().__call__(frame,event,arg)
        if not self.active:
            return
        name = frame.f_code.co_name
        if event == 'return' and name == 'installed_query_server' and arg and frame.f_locals.get('self') is self.owner:
            self.target = (arg[0]['UPDREAM_BASE_URL'], frame.f_locals['task'], arg[1])
        if event != 'call':
            return
        module = frame.f_globals.get('__name__')
        if module == 'scripts.migrate_sql_bounds' and name == 'apply':
            self.operations['migration'] += 1
        if module == 'multiprocessing.process' and name == 'start' and self.selector == DOMAINS:
            child = frame.f_locals['self']
            target = getattr(child,'_target',None)
            if (getattr(target,'__name__',None) == 'reserve' and getattr(target,'__module__',None) == '__main__'
                    and len(self.domains) < 7 and len(child._args)==3):
                self.domains.append((child._args[0],child))
        if module == 'shared.external_reconciliation':
            self.operations['query.'+name] += 1
        if self.selector in VISION and name == 'invoke' and frame.f_locals.get('self') is self.owner and len(self.calls)<3:
            self.calls.append(frame.f_locals.get('kind'))
        if name == 'do_POST' and getattr(frame.f_locals.get('self'),'server',None) is getattr(self.owner,'server',False):
            self.operations['loopback'] += 1

    def complete(self):
        if self.selector == DOMAINS:
            return (self.database and self.database.startswith(b'xiaobai_claim_check_v4_discovery_')
                    and not self.active and self.methods == 1 and self.assertions >= 8 and not self.statements
                    and not self.tools and not self.foreign and not self.external and not self.http and not self.statuses
                    and len(self.spawned)==6 and self.spawned==[('reserve', p) for _,p in self.domains] and [role for role,_ in self.domains] == ['image']*3 + ['video']*3
                    and len({p.pid for _,p in self.domains})==6
                    and all(p.pid and p.exitcode==0 for _,p in self.domains))
        if (self.foreign or self.active or self.methods != 1 or self.tools or self.http or self.statuses
                or not 0 < self.assertions <= 100000 or self.external != len(self.children) or self.spawned
                or self.restore or self.admin_ops or any(path.exists() for path in self.homes)):
            return False
        if self.selector in VISION:
            expected = VISION[self.selector]
            return (self.calls == expected and self.operations['loopback'] == len(expected)
                    and self.owner.server.request_ids == ['original-request'] * len(expected)
                    and self.owner.server.requests == len(expected) and not self.owner.thread.is_alive()
                    and not self.statements and not self.external)
        if not self.database:
            return False
        if self.selector == DDL:
            return not self.statements and not self.external and self.operations['migration'] == 1
        if self.selector in (HOMES,BOUNDS,POLICY):
            if self.statements:
                return False
        elif not 0 < self.statements <= 100000:
            return False
        if self.selector == POLICY:
            return (not self.external and self.operations['query.lookup_identity'] == 3
                    and self.operations['query.release_seconds'] >= 2)
        roles = [role for role,_ in self.children]
        if self.selector in CLI:
            if not self.target or len(self.target[2]) != 1 or self.target[1] not in self.target[2][0]:
                return False
            if roles != (['nohome','lookup'] if self.selector == NO_HOME else ['lookup']):
                return False
        elif self.selector in ARCHIVE:
            if roles != ['archive']:
                return False
        elif roles != [role for role,_ in PROBES.get(self.selector,[])]:
            return False
        if len({p.pid for _,p in self.children}) != len(roles):
            return False
        for role, proc in self.children:
            if not proc.pid or type(proc.returncode) is not int:
                return False
            if role == 'nohome':
                if not 1 <= proc.returncode <= 127:
                    return False
            elif role in ('heartbeat','limit'):
                if proc.pid not in self.terminated or proc.returncode not in (-15,-9):
                    return False
            elif proc.returncode != 0:
                return False
        return True
