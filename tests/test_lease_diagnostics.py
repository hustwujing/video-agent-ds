"""Deterministic heartbeat cycles without a database or wall-clock sleeps."""
import unittest
from unittest.mock import Mock, patch
from contextlib import nullcontext
from pymysql.err import OperationalError
from shared import lease


class LeaseDiagnostics(unittest.TestCase):
    def run_cycles(self, table, outcomes, *, sink_failure=False):
        stop=Mock()
        stop.wait.side_effect=[False]*len(outcomes)+[True]
        stop.is_set.return_value=False
        lost=lease.Event()
        def immediate(target, **kwargs):
            return Mock(start=target)
        with patch.object(lease,'Event',side_effect=[stop,lost]), patch.object(lease,'Thread',immediate), \
                patch.object(lease,'tx',side_effect=outcomes), patch('shared.telemetry.event') as log:
            if sink_failure:
                log.side_effect=OSError('full')
            with lease.heartbeat(table,'owned','private-lease') as check:
                if lost.is_set():
                    with self.assertRaises(lease.LeaseLost):
                        check()
                else:
                    check()
        self.assertNotIn('private',str(log.call_args_list))
        return lost.is_set(),log.call_args_list

    def cursor(self, updates, rowcount=1):
        cur=Mock(rowcount=rowcount)
        cur.execute.side_effect=updates
        cur.fetchone.side_effect=[{'until_at':'later'},None]
        return nullcontext(cur)

    def test_db_retry_recovery_and_fencing(self):
        error=OperationalError(1205,'private sql')
        lost,events=self.run_cycles('conversations',[error]*5+[
            self.cursor([1,1,1,1]),self.cursor([1,0])])
        self.assertTrue(lost)
        self.assertEqual([e.kwargs['consecutive_failures'] for e in events],[1,2,4,5,0])
        self.assertEqual(events[0].kwargs['exception_chain'][0]['database_code'],1205)
        self.assertEqual(events[-2].args[0],'lease.renew_recovered')
        self.assertEqual(events[-1].kwargs['reason'],'not_renewed')

    def test_projection_mismatch(self):
        for table in ('conversations','media_jobs'):
            lost,events=self.run_cycles(table,[self.cursor([1,1,1,1],0)])
            self.assertTrue(lost)
            self.assertEqual(events[-1].kwargs['reason'],'projection_mismatch')

    def test_deadline_and_diagnostic_failure(self):
        for broken in (False,True):
            lost,events=self.run_cycles('media_jobs',[self.cursor([1,0,1,1])],sink_failure=broken)
            self.assertTrue(lost)
            self.assertEqual(events[-1].kwargs['reason'],'allocation_deadline')


class SchedulerDiagnostics(unittest.TestCase):
    def test_execution_errors_do_not_poison_claim_or_replay_completed_work(self):
        from concurrent.futures import Future
        from shared.scheduler_diagnostics import reap
        for phase in ('director_execution','media_execution','sandbox_cleanup','external_reconcile'):
            failed,done,pending=Future(),Future(),Future()
            failed.set_exception(OperationalError(1213,'private query'))
            done.set_result(None)
            active={failed,done,pending}
            with patch('shared.telemetry.event',side_effect=OSError('full')) as log:
                reap(active,phase)
                reap(active,phase)
            self.assertEqual(active,{pending})
            log.assert_called_once()
            self.assertEqual(log.call_args.kwargs['error_phase'],phase)
            self.assertEqual(log.call_args.kwargs['exception_chain'][0]['database_code'],1213)
            self.assertNotIn('private',str(log.call_args))
