import unittest
from scripts import corrupt_video_evidence as probe


class ProbeEvidence(unittest.TestCase):
    def fixture(self):
        call = dict(conversation_id='cid', turn_id='turn', trace_id='trace', call_id='call')
        job = dict(conversation_id='cid', turn_id='turn', trace_id='trace', job_id='job')
        callback = dict(job, turn_id='resume', origin_turn_id='turn')
        rows = []

        def emit(event, ids, source='service_log_2', **kwargs):
            rows.append(dict(dict(event=event, identities=ids, source_id=source, line=len(rows)+1,
                                  sha256=str(len(rows)), signals=[], data={}), **kwargs))

        emit('mcp.start', call, 'service_log_1', operation='video_read', outcome='started')
        emit('job.enqueued', dict(call, job_id='job'), 'service_log_1')
        emit('mcp.end', call, 'service_log_1', operation='video_read', outcome='completed')
        emit('job.start', job)
        emit('cli.start', job, operation='video-read')
        emit('cli.end', job, operation='video-read', data={'exit_code':1},
             reason='subprocess_exited_nonzero', signals=['exit_code','structured_error'],
             error_code='subprocess_nonzero_exit', error_phase='execution')
        fault = dict(status='failed', error_code='video_probe_failed', error_phase='video_probe',
                     signals=['failed_or_unknown_outcome','structured_error'])
        emit('job.result.prepared', job, failed_video_probe=True, side_effect_state='none',
             reason='video_probe_failed', data={'result_count':0}, **fault)
        emit('turn.enqueued', callback)
        emit('job.end', job, **fault)
        emit('case.assertion', callback, 'process_output', case=probe.SELECTOR, operation=probe.POINT,
             phase='execution', outcome='passed', data={'result_count':0})
        return rows

    def test_fault_requires_single_ordered_original_attempt_and_callback(self):
        rows = self.fixture()
        self.assertEqual(len(probe.match(rows, 'cid')), 3)
        self.assertFalse(rows[8]['data'])
        self.assertFalse(probe.match(rows, 'other'))
        for index, item in enumerate(rows):
            self.assertFalse(probe.match(rows[:index] + rows[index+1:], 'cid'))
            self.assertFalse(probe.match(rows + [item], 'cid'))
            changed = dict(item, identities=dict(item['identities'], conversation_id='other'))
            self.assertFalse(probe.match(rows[:index] + [changed] + rows[index+1:], 'cid'))

    def test_wrong_error_or_side_effect_is_not_expected(self):
        for i, change in ((1,dict(line=9)), (2,dict(operation='custom')), (5,dict(data={'exit_code':2})),
                          (6,dict(side_effect_state='unknown')), (8,dict(error_code='execution_failed')),
                          (8,dict(signals=['log_level'])), (9,dict(outcome='not_checked'))):
            rows = self.fixture()
            rows[i].update(change)
            self.assertFalse(probe.match(rows, 'cid'))
