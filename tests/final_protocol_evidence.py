"""Measure owned migration, quota, cursor and projection operations in the SQL regression."""
import os

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db


ROUTES = {
    'test_every_application_table_has_surrogate_primary_and_audit_fields':
        ['mysql.inspect_schema'],
    'test_final_migration_preserves_deployed_rows_and_rebuilds_projections':
        ['migrate_final_protocol.apply']*2,
    'test_backup_restore_preserves_final_schema_rows_and_triggers':
        ['maintenance.snapshot','maintenance.restore_into_empty'],
    'test_conversation_deletion_is_bounded_and_resumable':
        ['conversation_deletion.process_pages','conversation_deletion.process_one'],
    'test_usage_reconciliation_keeps_a_persistent_bounded_cursor':
        ['material_indexer.reconcile_usage']*3,
    'test_sse_shards_are_internal_and_cross_limiter_quota_is_global':
        ['sse_limit.acquire','sse_limit.reject_duplicate','migrate_final_protocol.rebuild_projections',
         'sse_limit.race','sse_limit.race'],
    'test_workspace_projection_replacement_is_atomic_and_bounded':
        ['workspace_projection.replace','workspace_projection.reject_overflow'],
}


class FinalProtocolEvidence:
    def observed(self, name, invoke):
        identity = os.environ['XIAOBAI_DB_NAME']
        self.assertIn(identity,self.names)
        self.observed_databases.append(identity)
        def summarize(result):
            count = result if type(result) in (int,bool) else len(result) if isinstance(result,(list,dict)) else 1
            return {'result_category':'observed_database_operation','result_count':count}
        point = self._testMethodName
        if name == 'material_indexer.reconcile_usage':
            point = 'usage_drift_page_' + str(len(self.trace.calls)+1)
        return self.trace.call(name,invoke,summarize,injection_point=point)

    def _callTestMethod(self,method):
        selector = self._testMethodName
        self.observed_databases=[]
        with DirectToolEvidence(selector,{'execution_id':self.name}) as self.trace:
            method()
            def routes():
                names=[call['name'] for call in self.trace.calls]
                self.assertEqual(names,ROUTES[selector])
                return {'matched_count':len(names),'expected_count':len(ROUTES[selector])}
            def effects():
                sql,args,expected=self.effect_check
                with db.tx() as cur:
                    cur.execute(sql,args)
                    measured=cur.fetchone()['n']
                self.assertEqual(measured,expected)
                return {'resource_count':int(measured),'expected_count':expected}
            def identity():
                with db.tx() as cur:
                    cur.execute('SELECT DATABASE() AS original')
                    current=cur.fetchone()['original']
                self.assertEqual(current,self.observed_databases[-1])
                self.assertEqual(current,self.names[-1])
                self.assertTrue(all(name.startswith('xiaobai_claim_check_final_') for name in self.names))
                expected=[self.names[-1]]*len(ROUTES[selector])
                if selector=='test_backup_restore_preserves_final_schema_rows_and_triggers':
                    expected=list(self.names)
                self.assertEqual(self.observed_databases,expected)
                return {'matched_count':len(self.observed_databases),'expected_count':len(expected)}
            self.trace.assertion('dedicated_tools_first',routes)
            self.trace.assertion('no_duplicate_side_effects',effects)
            self.trace.assertion('original_identity_preserved',identity)
