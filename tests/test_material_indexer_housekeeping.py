"""Material index availability is independent from bounded housekeeping."""

from contextlib import contextmanager
import unittest
from unittest.mock import Mock,patch

from shared import material_indexer


class Cursor:
    def __init__(self):self.calls=[];self.rowcount=1
    def execute(self,sql,args=None):self.calls.append((sql,args));return 1


class MaterialIndexerHousekeeping(unittest.TestCase):
    def test_cleanup_failure_is_logged_without_failing_the_index_cycle(self):
        failure=RuntimeError('owned cleanup fixture')
        with patch.object(material_indexer.obs,'event') as event:
            result=material_indexer.Indexer.housekeeping('conversation_deletion',Mock(side_effect=failure))
        self.assertIsNone(result)
        event.assert_called_once()
        self.assertEqual(event.call_args.kwargs['operation'],'conversation_deletion')

    def test_projection_diagnostics_do_not_expose_remote_text(self):
        check = 'Milvus caught-up count/checksum mismatch'
        self.assertEqual(material_indexer.index_failure(RuntimeError(check))['reason'], check)
        self.assertEqual(material_indexer.index_failure(RuntimeError('private')), {'exception_type':'RuntimeError'})
        self.assertEqual(material_indexer.index_failure(OSError(28,'private'))['errno'],28)

    def test_valid_reconcile_restores_error_state_to_ready(self):
        cursor=Cursor()
        @contextmanager
        def transaction():yield cursor
        indexer=material_indexer.Indexer();indexer.token='t'*32
        state={'active_collection':'valid','document_count':7,'checksum':'abc','state':'error','applied_change_id':0}
        with patch.object(material_indexer.db,'tx',transaction),patch.object(indexer,'snapshot',return_value=({'change_id':0,'search_document_count':7,'search_checksum':'abc'},Mock())),patch.object(material_indexer.material_search,'collection_checksum',return_value=(7,'abc')):
            self.assertTrue(indexer.reconcile(state))
        sql,args=cursor.calls[-1]
        self.assertIn('SET state=%s',sql);self.assertEqual(args[0],'ready');self.assertIsNone(args[2])

    def test_error_state_forces_immediate_reconcile(self):
        indexer=material_indexer.Indexer();state={'state':'error','active_collection':'valid'}
        indexer.renew=Mock(side_effect=[state,state,state,state]);indexer.should_rebuild=Mock(return_value=False)
        indexer.apply_active=Mock(return_value=False);indexer.due=Mock(return_value=False)
        indexer.reconcile=Mock(return_value=True);indexer.reconcile_usage=Mock();indexer.cleanup=Mock();indexer.report=Mock();indexer.release_retired=Mock();indexer.audit_unloaded=Mock();indexer.sweep_obsolete=Mock()
        with patch.object(material_indexer,'value',return_value=3600):indexer.cycle()
        indexer.reconcile.assert_called_once_with(state)


if __name__=='__main__':unittest.main(verbosity=2)
