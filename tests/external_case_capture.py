"""Observe isolated migration, provider capacity and vision HTTP deadline cases."""
from background_case_capture import BackgroundProfile

SQL_CASES = {
    'test_partial_migration_is_reentrant_and_preserves_original_events',
    'test_existing_drift_is_rejected_before_any_new_ddl',
    'test_maintenance_loss_stops_before_ddl',
    'test_backup_and_new_writes_survive_compatible_code_rollback',
    'test_archived_unknown_holds_domain_budget_but_not_other_domain',
    'test_rate_archiving_zero_share_and_rollback',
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
        self.domains = []

    def child(self, frame):
        # No external command belongs to these suites. The common observer
        # counts every subprocess and complete() rejects it, even on exit 0.
        return

    def __call__(self, frame, event, arg):
        super().__call__(frame,event,arg)
        if not self.active:
            return
        name = frame.f_code.co_name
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
                or not 0 < self.assertions <= 100000 or self.external or self.children or self.spawned
                or self.restore or self.admin_ops):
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
        return self.selector in SQL_CASES and 0 < self.statements <= 100000
