"""Observe the original loopback requests and durable settlements in owned suites."""
import hashlib
import json
import sys

from background_case_capture import BackgroundProfile
from shared import db
from background_faults import GATEWAY_FAULTS, RELAY_FAULTS


PARSER = 'test_multiline_data_boundary_and_frame_size_limit'
COUNT = 'test_read_only_count_tokens_creates_no_paid_intent'
CRASH = 'test_process_death_after_post_keeps_identity_until_injected_expiry'
PRECONNECT = 'test_preconnect_failure_releases_local_occupancy'
RACE = 'test_two_gateway_processes_share_one_global_pending_slot'
BURST = 'test_thousand_gateway_arrivals_respect_equal_share_before_sql'
SPLITS = {'test_native_split_lf_terminal_frame_completes_and_checkpoints',
          'test_native_split_crlf_terminal_frame_completes_and_checkpoints'}
NATIVE = SPLITS | {'test_native_sdk_receives_provider_rejection_detail_without_repost'}
CALIBRATION = 'test_shadow_then_enabled'
GATEWAY = {CALIBRATION, RACE, BURST, 'test_http_budget_rejections_keep_original_balance',
           'test_http_complete_preserves_original_identity_and_settles',
           'test_http_slow_headers_total_deadline_blocks_changed_retry',
           'test_http_heartbeat_cannot_extend_total_deadline',
           'test_http_lost_headers_keeps_budget_and_stops_retry',
           'test_http_known_rejection_can_retry_after_no_effect'}
TWO = {'test_http_complete_preserves_original_identity_and_settles',
       'test_sse_success_allows_immediate_distinct_next_step',
       'test_explicit_rejection_permits_bounded_original_retry',
       'test_http_known_rejection_can_retry_after_no_effect', CRASH}
THREE = 'test_malformed_and_oversize_error_bodies_never_escape_to_client'
CRASH_HASH = 'b94e0438de32f875d22dcbdbe56aca0df3573d78e1cc93b1121e435777092776'


class RelayProfile(BackgroundProfile):
    def __init__(self, method):
        super().__init__(method)
        self.posted = []
        self.rows = None
        self.scope_args = []
        self.ports = set()
        self.native_session = None
        self.gateway = self.selector in GATEWAY

    def snapshot(self):
        if self.selector in (PARSER, BURST):
            return
        expected = self.owner.name.encode()
        if not self.database or self.database != expected:
            raise AssertionError('Unbound model request database')
        table = 'model_gateway_requests' if self.gateway else 'director_model_requests'
        with db.connect() as connection, connection.cursor() as cur:
            if connection.db not in (self.database,self.owner.name):
                raise AssertionError('Unexpected model request database')
            cur.execute(f'SELECT request_id,state FROM {table} ORDER BY id LIMIT 5')
            self.rows = [(r['request_id'],r['state']) for r in cur.fetchall()]
        self.operations.update('sql_' + state for _,state in self.rows)

    def child(self, frame):
        args = frame.f_locals.get('args')
        if not isinstance(args,(list,tuple)) or self.children:
            return
        args = list(args)
        if self.selector == CRASH:
            if (len(args) != 5 or args[:2] != [sys.executable,'-c']
                    or hashlib.sha256(args[2].encode()).hexdigest() != CRASH_HASH
                    or args[3] not in self.ports or args[4] not in self.scope_args):
                return
            role = 'killed_relay'
        elif self.selector == RACE:
            if (len(args) != 13 or args[:7] != [sys.executable,'-m','uvicorn','main:app','--app-dir','model-gateway','--fd']
                    or args[8:] != ['--lifespan','off','--log-level','critical','--no-access-log']
                    or not args[7].isdigit() or tuple(frame.f_locals['pass_fds']) != (int(args[7]),)):
                return
            role = 'gateway'
        elif self.selector in NATIVE:
            from deepseek_harness_runtime import resolve_bundled_launch_args
            prefix = ['setsid',*resolve_bundled_launch_args(),'--profile','sdk-minimal','--patch']
            if args[:len(prefix)] != prefix or len(args) != len(prefix)+1:
                return
            role = 'native'
        else:
            return
        self.children.append((role,frame.f_locals['self']))

    def __call__(self, frame, event, arg):
        super().__call__(frame,event,arg)
        if not self.active or event not in ('call','return'):
            return
        if frame.f_code is self.method and event == 'call':
            self.owner.addCleanup(self.snapshot)
        name = frame.f_code.co_name
        if name not in {'scope','do_POST','feed','__init__','session','run','checkpoint','grant','forward'}:
            return
        module = frame.f_globals.get('__name__')
        receiver = frame.f_locals.get('self')
        if (event == 'return' and name == 'scope' and receiver is self.owner and len(self.scope_args)<4):
            self.scope_args.append(json.dumps(arg))
        if module == self.owner.__class__.__module__:
            if name == '__init__' and event == 'return' and type(receiver).__name__ == 'Upstream':
                if len(self.ports)<4 and receiver.server_address[0] == '127.0.0.1':
                    self.ports.add('http://127.0.0.1:'+str(receiver.server_port))
            if name == 'grant' and event == 'call':
                self.operations['grant'] += 1
            if name == 'do_POST' and event == 'call':
                self.operations['received'] += 1
                if (receiver.client_address[0] != '127.0.0.1' or receiver.server.server_address[0] != '127.0.0.1'
                        or receiver.path != ('/v1/messages/count_tokens' if self.selector == COUNT else '/v1/messages')
                        or len(self.posted) >= 4):
                    self.foreign = True
                else:
                    self.posted.append(receiver.headers.get('x-client-request-id'))
        if module == 'model_trace' and event == 'call':
            if name == 'feed' and type(receiver).__name__ == 'StreamBoundary':
                self.operations['stream_boundary'] += 1
            if name == 'forward':
                self.operations['relay'] += 1
        if module == 'shared_runtime' and event == 'return':
            if name == 'session' and arg is not None:
                self.native_session = arg
            if name == 'checkpoint' and arg and 'session.v4.jsonl' in arg:
                self.operations['checkpoint'] += 1
        if name == 'run' and receiver is not None and receiver is self.native_session and event == 'call':
            self.operations['native_session'] += 1

    def verified_faults(self, observer):
        failed = {request for request, state in self.rows or [] if state in ('unknown','rejected')}
        return (observer.complete() and failed == observer.models
                and all(request in failed for request in observer.transport_ids))

    def complete(self):
        case = self.selector
        if (not self.database or self.foreign or self.active or self.methods != 1 or self.tools
                or not 0 < self.assertions <= 10000 or self.spawned or self.restore):
            return False
        if case in {PARSER,BURST}:
            return (not self.statements and not self.posted and not self.external and self.rows is None
                    and (self.operations['stream_boundary'] == 3 if case == PARSER else
                         self.operations['grant'] == 2 and self.owner.submissions == 0))
        if not self.rows or not 0 < self.statements <= 10000:
            if case != COUNT or self.rows != [] or not 0 < self.statements <= 10000:
                return False
        if case in NATIVE:
            child = ('native',(0,))
            if self.operations['native_session'] != 1 or self.operations['checkpoint'] != int(case in SPLITS):
                return False
        elif case == CRASH:
            child = ('killed_relay',(-9,))
        elif case == RACE:
            child = ('gateway',(-15,0))
        else:
            child = None
        if self.external != int(bool(child)) or self.external != len(self.children):
            return False
        if child and (self.children[0][0] != child[0] or self.children[0][1].returncode not in child[1]):
            return False
        if case == COUNT:
            return self.rows == [] and self.posted == [None] and self.operations['relay'] == 1
        size = 3 if case in (THREE, CALIBRATION) else 2 if case in TWO else 1
        expected = ['completed'] * size
        faults = (GATEWAY_FAULTS if self.gateway else RELAY_FAULTS).get(case,[])
        errors = [fields['status'] for event,_,_,fields in faults if event.endswith('.model_result')]
        expected[:len(errors)] = errors
        if case == CRASH:
            expected[0] = 'expired_unknown'
        ids = [request for request,_ in self.rows]
        if (len(set(ids)) != size or not all(ids) or [state for _,state in self.rows] != expected
                or self.posted != ([] if case == PRECONNECT else ids)):
            return False
        if self.gateway:
            return self.owner.identities == self.posted and self.owner.submissions == size
        return self.operations['relay'] == size - int(case == CRASH)
