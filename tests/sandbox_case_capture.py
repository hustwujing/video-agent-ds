"""Bound sandbox acceptance to original SDK subprocesses and loopback requests."""
import os
import re
from pathlib import Path
import sys

from background_case_capture import BackgroundProfile

CREATE = 'SandboxCreate'
REFUSALS = 'test_command_explicit_errors'
COMMANDS = {REFUSALS, 'test_command_silent_launch_retains_unknown', 'test_command_keepalive_does_not_extend_deadline',
            'test_command_stream_receives_probe_output', 'test_command_background_receives_start',
            'test_command_expired_never_dispatches'}
BLOCKED = {'test_command_silent_launch_retains_unknown', 'test_command_keepalive_does_not_extend_deadline'}
PARENT = 'test_create_parent_death_closes_original_request_without_replay'
EXPIRED = 'test_create_expired_preparation_does_not_start_provider'
DELETE = 'test_post_create_cleanup_auth_error_is_not_creation_rejection'
REFUSED = 'test_explicit_create_refusals_close_original_and_never_auto_recreate'
LIMIT = {'test_oversized_create_receipt_keeps_unknown_identity_without_replay',
         'test_create_trickle_has_total_deadline_and_never_replays'}
CONTROL = 'test_real_sdk_control_process_uses_get_delete_only_and_original_metadata'
PROBES = 'test_control_process_total_deadline_and_output_are_bounded'
PAGER = 'test_known_cleanup_runs_before_broken_inventory_and_inventory_is_one_page'
CRASH = 'test_crashed_cleanup_claim_is_recovered_by_another_process'
PARENT_SCRIPT = ("import json,sys;sys.path.insert(0,'edit-worker');import sandbox_create;"
                 "sandbox_create.create(json.load(sys.stdin),deadline=30)")


class SandboxProfile(BackgroundProfile):
    def __init__(self, method):
        super().__init__(method)
        self.creates = type(self.owner).__name__ == CREATE
        self.jobs = set()
        self.endpoints = {}
        self.requests = []

    def child(self, frame):
        args = frame.f_locals.get('args')
        if not isinstance(args, list) or len(self.children) >= (4 if self.selector == REFUSALS else 3):
            return
        if self.selector == PARENT and args == [sys.executable,'-c',PARENT_SCRIPT]:
            role = 'parent'
        elif self.selector in COMMANDS and args == [sys.executable, '-I',
                str(Path(__file__).resolve().parents[1] / 'edit-worker' / 'sandbox_commands.py'), str(os.getpid())]:
            role = 'command'
        elif self.creates and args == [sys.executable,'-m','sandbox_create',str(os.getpid())]:
            role = 'create'
        elif self.selector == CONTROL and args == [sys.executable,'-m','shared.sandbox_control']:
            role = 'control'
        elif self.selector == PROBES and args == [sys.executable,'-c','import time;time.sleep(30)']:
            role = 'timeout'
        elif self.selector == PROBES and args == [sys.executable,'-c',"print('x'*100000)"]:
            role = 'flood'
        elif self.selector == CRASH and len(self.jobs) == 1:
            script = ("import sys;sys.path[:0]=['edit-worker','experiments/video-agent'];"
                      "import aliyun;aliyun.claim_cleanup(" + repr(dict(id=next(iter(self.jobs)),sandbox_retries=0)) + ")")
            if args != [sys.executable,'-c',script]:
                return
            role = 'claim'
        else:
            return
        self.children.append((role,frame.f_locals['self']))

    def __call__(self, frame, event, arg):
        super().__call__(frame,event,arg)
        if not self.active:
            return
        name = frame.f_code.co_name
        if event == 'return' and frame.f_locals.get('self') is self.owner:
            if name == 'job' and isinstance(arg,dict) and len(self.jobs) < 4:
                self.jobs.add(arg.get('id'))
            if name == 'server' and arg and len(self.endpoints) < 4:
                opts, calls = arg[:2]
                url = opts.get('api_url','')
                if re.fullmatch(r'http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}',url):
                    self.endpoints[url] = calls
        if event != 'call':
            return
        module = frame.f_globals.get('__name__')
        if module in ('sandbox_commands','sandbox_create','shared.sandbox_control','aliyun'):
            self.operations[module+'.'+name] += 1
        if name in ('do_POST','do_DELETE','do_GET') and len(self.requests) < 8:
            server = getattr(frame.f_locals.get('self'),'server',None)
            if server and server.server_address[0] == '127.0.0.1':
                self.requests.append((name,'http://127.0.0.1:'+str(server.server_port)))

    def sdk_calls(self):
        if self.selector in COMMANDS:
            expected = [] if self.selector == 'test_command_expired_never_dispatches' else ['do_POST']
            count = 4 if self.selector == REFUSALS else 1
            expected *= count
            return (self.operations['sandbox_commands.run'] == count and not self.endpoints
                    and [verb for verb, _ in self.requests] == expected)
        if self.selector == CONTROL:
            return (len({url for _,url in self.requests}) == 1
                    and [method for method,_ in self.requests] == ['do_DELETE','do_GET'])
        if not self.creates:
            return not self.requests
        n = 3 if self.selector == REFUSED else 1
        if len(self.endpoints) != n:
            return False
        if self.selector == EXPIRED:
            return not self.requests and not any(self.endpoints.values())
        paths = ['/sandboxes'] + (['DELETE /sandboxes/owned-original'] if self.selector == DELETE else [])
        expected = ['do_POST'] + (['do_DELETE'] if self.selector == DELETE else [])
        if self.requests != [(method,url) for url in self.endpoints for method in expected]:
            return False
        jobs, tokens = set(), set()
        for calls in self.endpoints.values():
            if [path for path,_ in calls] != paths:
                return False
            metadata = calls[0][1].get('metadata',{})
            jobs.add(metadata.get('job_id'))
            tokens.add(metadata.get('allocation_token'))
        return (jobs == ({'1'*32} if self.selector == PARENT else self.jobs)
                and len(jobs) == len(tokens) == n and all(re.fullmatch('[0-9a-f]{32}',v or '') for v in tokens))

    def verified_faults(self, observer):
        if not observer.complete() or len(observer.sandbox_events) != len(observer.rows):
            return False
        expected = [calls[0][1].get('metadata',{}) for calls in self.endpoints.values() if calls]
        failed, allocations = [], {}
        for event, job, token, allocation in observer.sandbox_events:
            if not job or job not in self.jobs:
                return False
            if event == 'sandbox.create.failed':
                failed.append((job,token))
            elif event == 'sandbox.creation.rejected' or event == 'job.result.prepared':
                if not failed or failed[-1][0] != job:
                    return False
            if event in ('sandbox.cleanup.failed','sandbox.inventory.failed','sandbox.creation.rejected'):
                if not allocation or allocations.setdefault(job,allocation) != allocation:
                    return False
        return not failed or failed == [(m.get('job_id'),m.get('allocation_token')) for m in expected]

    def complete(self):
        if (not self.database or self.foreign or self.active or self.methods != 1 or self.tools or self.http
                or self.statuses or self.restore or self.admin_ops or self.spawned or not 0 < self.assertions <= 100000
                or self.external != len(self.children) or not self.sdk_calls()):
            return False
        if self.selector in COMMANDS - BLOCKED - {REFUSALS} or self.selector in (PARENT, CONTROL, PAGER, PROBES):
            if self.statements:
                return False
        elif not 0 < self.statements <= 100000:
            return False
        if self.selector == PAGER and self.operations['shared.sandbox_control.execute'] != 2:
            return False
        expected = {CONTROL:['control'], PROBES:['timeout','flood'], CRASH:['claim'], PARENT:['parent'], EXPIRED:[]}
        roles = expected.get(self.selector,['create'] * len(self.endpoints) if self.creates else [])
        if self.selector in COMMANDS:
            roles = [] if self.selector == 'test_command_expired_never_dispatches' else ['command'] * (4 if self.selector == REFUSALS else 1)
        if [role for role,_ in self.children] != roles or len({p.pid for _,p in self.children}) != len(roles):
            return False
        for role, proc in self.children:
            if not proc.pid or proc.returncode is None:
                return False
            if self.selector in BLOCKED or self.selector in LIMIT or role in ('timeout','flood'):
                if proc.pid not in self.terminated or proc.returncode not in (-15,-9,0):
                    return False
                if (self.selector in BLOCKED or role == 'timeout' or self.selector.startswith('test_create_trickle')) and proc.returncode == 0:
                    return False
            elif proc.returncode != (-9 if role == 'parent' else 0):
                return False
        return True
