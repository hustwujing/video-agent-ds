"""Bind credit case acceptance to the actual SQL driver, assertions and owning schema."""
import sys
import threading
from uuid import uuid4

from shared import telemetry
from sql_case_capture import Profile, emit, outcome


class CreditEvidence:
    ledger_database = None
    captured_faults = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.run_pagination_check import isolated_storage
        cls.storage_counts = cls.enterClassContext(isolated_storage())

    def run(self, result=None):
        # As in sql_case_capture, emit evidence only after a clean run including
        # schema cleanup. Profile both the main thread and all race participants.
        if result is None or sys.getprofile() or threading.getprofile() or threading.active_count() != 1:
            return super().run(result)
        selector = self._testMethodName
        scope = dict(case=selector, execution_id=uuid4().hex)
        profile = Profile(getattr(self, selector))
        if self.ledger_database:
            profile.database = self.ledger_database.encode()
        previous, count = outcome(result), result.testsRun
        with telemetry.bind(**scope):
            start = emit(dict(**scope, event='case.phase', phase='execution', outcome='started'))
            threading.setprofile(profile)
            try:
                sys.setprofile(profile)
                returned = super().run(result)
                intact = sys.getprofile() is profile and threading.getprofile() is profile
            finally:
                sys.setprofile(None)
                threading.setprofile(None)
            if (not intact or not profile.complete() or threading.active_count() != 1
                    or outcome(result) != previous or result.testsRun != count + 1):
                return returned
            end = emit(dict(**scope, event='case.phase', phase='execution', outcome='completed',
                            result_count=profile.statements, matched_count=profile.assertions))
            sources = [{'source_id': 'process_output'}]
            logs = dict(complete=True, sources=sources, phases=['execution'],
                        phase_refs={'execution': [start, end]},
                        errors=self.captured_faults.errors(self, end) if self.captured_faults else [])
            routing = dict(complete=True, mode='not_applicable', sources=sources, absence_asserted=True,
                           agent_calls=profile.tools, reason='Isolated credit SQL, no Agent, tool or subprocess calls')
            emit(dict(case=selector, passed=True, acceptance=dict(schema_version=1,
                      identities=dict(execution_id=scope['execution_id']), collection_scope='isolated_process',
                      process_logs=logs, tool_routing=routing)))
        return returned
