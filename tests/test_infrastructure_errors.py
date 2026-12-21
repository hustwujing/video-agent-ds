"""Inject secondary failures without remote calls or application credentials."""
import unittest
from unittest.mock import MagicMock, patch
from pymysql.err import OperationalError
from shared import db, objects, priority_cache, process
from shared.errors import OperationError


class InfrastructureErrors(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('shared.error_diagnostics._infra_samples',{}))
        self.log=self.enterContext(patch('shared.telemetry.event'))
        self.connection=MagicMock()
        self.connection.__enter__.return_value=self.connection
        self.enterContext(patch.object(db,'connect',return_value=self.connection))
        self.publish=[self.enterContext(patch.object(module,'publish')) for module in
                      (priority_cache,db.turn_ready,db.media_ready,db.event_wakeup)]

    def test_rollback_cannot_replace_commit_error(self):
        primary=OperationalError(2013,'private SQL')
        self.connection.commit.side_effect=primary
        self.connection.rollback.side_effect=OperationalError(2006,'private host')
        with self.assertRaises(OperationalError) as caught:
            with db.tx():pass
        self.assertIs(caught.exception,primary)
        self.assertIn('2006',str(self.log.call_args_list))
        self.assertNotIn('private',str(self.log.call_args_list))
        for publish in self.publish:publish.assert_not_called()

    def test_post_commit_independent_channels(self):
        self.connection.__exit__.side_effect=OSError('private close')
        for publish in self.publish[:3]:publish.side_effect=OSError('private socket')
        with db.tx() as cursor:
            cursor.ready_media.add('owned')
        for publish in self.publish:publish.assert_called_once()
        self.connection.commit.assert_called_once()
        self.connection.rollback.assert_not_called()
        self.assertNotIn('private',str(self.log.call_args_list))

    def test_diagnostics_do_not_override_storage_corruption(self):
        store=MagicMock(profile='bos',bucket='fixture')
        store.invalid_size=objects.ObjectStore.invalid_size
        stream=MagicMock()
        stream.close.side_effect=OSError('private stream')
        store.client.get_object.return_value={'Body':stream,'ContentLength':2}
        self.log.side_effect=OSError('log full')
        with self.assertRaises(OperationError) as caught:
            list(objects.ObjectStore.iter_bytes(store,{'storage':'bos'},0,0))
        self.assertEqual(caught.exception.failure.code,'stored_file_corrupt')
        stream.close.assert_called_once()

    def test_priority_read_failure_is_observable_without_sql(self):
        with patch.object(priority_cache.live_state,'client',side_effect=OSError('private endpoint')):
            for _ in range(3):
                self.assertEqual(priority_cache.candidate(None,'owned'),(None,0,'normal'))
        self.log.assert_called_once()
        self.assertNotIn('private',str(self.log.call_args))
        db.connect.assert_not_called()

    def test_both_exit_errors_preserve_original_cause(self):
        primary=ValueError('primary')
        cause=OSError('private')
        self.connection.cursor.return_value.__exit__.side_effect=OSError('cursor')
        self.connection.__exit__.side_effect=OSError('connection')
        with self.assertRaises(ValueError) as caught:
            with db.tx():raise primary from cause
        self.assertIs(caught.exception,primary)
        self.assertIs(primary.__cause__,cause)
        self.connection.rollback.assert_called_once()
        for publish in self.publish:publish.assert_not_called()

    def test_terminate_failure_still_escalates_and_preserves_cancel(self):
        with patch.object(process.subprocess,'Popen'), patch.object(process,'kill_group',
                side_effect=[OSError('private'),None]) as kill:
            with self.assertRaisesRegex(RuntimeError,'cancelled'):
                process.run(['fixture'],timeout=1,check=MagicMock(side_effect=RuntimeError('cancelled')))
        self.assertEqual(kill.call_count,2)
        self.assertEqual(kill.call_args.args[1],process.signal.SIGKILL)

    def test_deadline_keeps_socket_cause(self):
        from shared.http_deadline import connection_deadline
        cause=ConnectionResetError('private')
        with patch('shared.http_deadline.Timer') as timer:
            with self.assertRaises(TimeoutError) as caught:
                with connection_deadline(MagicMock(),1):
                    timer.call_args.args[1]()
                    raise cause
        self.assertIs(caught.exception.__cause__,cause)
