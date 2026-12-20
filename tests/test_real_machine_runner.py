import unittest
from unittest.mock import patch
import json
import os
from pathlib import Path
import tempfile
import hashlib
import sys
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import run_real_user_chaos_matrix as user_cases
import run_real_material_shoot as material_cases
from shared.admission import Overloaded

from scripts import run_real_machine_cases as runner


class RealMachineRunner(unittest.TestCase):
    def test_capacity_parent_and_child_share_only_fresh_owned_sources(self):
        from scripts import ultimate_session as session
        with tempfile.TemporaryDirectory(dir=runner.ROOT/'.data') as root:
            env = {'XIAOBAI_AUDIT_OUTPUT':root}
            work, paths = session.prepare(env)
            child = {**env, session.SESSION:work.name}
            self.assertEqual(session.start(child), (work, paths))
            self.assertEqual(len(paths), 6)
            with self.assertRaises(FileExistsError):
                session.start(child)
            with self.assertRaises(ValueError):
                session.start({**env, session.SESSION:'../other'})
            for action in ('replace','write'):
                work, paths = session.prepare(env)
                if action == 'replace':
                    paths[0].unlink()
                    paths[0].symlink_to(paths[1])
                else:
                    paths[0].write_text('old')
                with self.assertRaises(ValueError):
                    session.start({**env, session.SESSION:work.name})

    def test_recorded_session_reads_exact_sources_and_rejects_escape(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);session=root/'owned';session.mkdir()
            names=['api-2.log','api-1.log','executor-0.log','executor-1.log','executor-2.log','capacity-events.log']
            raw=b'{"event":"case.phase","phase":"execution","execution_id":"owned"}\n'
            for name in names:(session/name).write_bytes(raw)
            case={'selector':'owned','acceptance_policy':{'schema_version':1,'log_phases':['execution'],
                'expected_errors':[],'agent_required':False}}
            result=runner.verify_recorded_session(case,{'identities':{'execution_id':'owned'}},names,
                owned_root=root,execution_id='owned')
            self.assertFalse(result['business_execution_verified'])
            self.assertEqual(len(result['collection']['sources']),6)
            self.assertTrue(all(row['sha256']==hashlib.sha256(raw).hexdigest() for row in result['collection']['sources']))
            self.assertEqual(result['acceptance']['status'],'needs_review')
            (session/names[0]).unlink();(session/names[0]).symlink_to(session/names[1])
            with self.assertRaises(ValueError):runner.verify_recorded_session(case,{},names,owned_root=root,execution_id='owned')
            with self.assertRaises(ValueError):runner.verify_recorded_session(case,{},names,owned_root=root,execution_id='../owned')

    def test_recorded_session_truncation_and_wrong_identity_never_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);session=root/'owned';session.mkdir()
            names=['api-2.log','api-1.log','executor-0.log','executor-1.log','executor-2.log','capacity-events.log']
            for name in names:(session/name).write_bytes(b'{}\n')
            (session/names[0]).write_bytes(b'x'*(4*1024*1024+1))
            result=runner.verify_recorded_session({'selector':'owned'}, {'identities':{'execution_id':'other'}},
                names,owned_root=root,execution_id='owned')
            self.assertEqual(result['acceptance']['status'],'needs_review')
            self.assertIn('recorded_source_changed_or_limit',result['collection']['missing'])
            self.assertIn('recorded_session_identity_mismatch',result['collection']['missing'])
            self.assertLessEqual(sum(row['bytes'] for row in result['collection']['sources']),4*1024*1024)

    def test_case_specific_units_do_not_share_report_files(self):
        first={'suite_command':'tests/run_real_paid_matrix.py','suite_args':['--case','one','--output','.data/one.json']}
        second={'suite_command':'tests/run_real_paid_matrix.py','suite_args':['--case','two','--output','.data/two.json']}
        self.assertNotEqual(runner.unit_key(first),runner.unit_key(second))

    def test_parallel_overlap_is_measured(self):
        rows={'a':{'started_epoch':1.,'finished_epoch':4.},'b':{'started_epoch':2.,'finished_epoch':3.},
              'exclusive':{'started_epoch':5.,'finished_epoch':6.}}
        self.assertEqual(runner.observed_parallel(rows),2)


    def test_unreached_selector_in_failed_suite_is_not_run(self):
        suite={'passed':False,'case_ids':['first','second'],'output':'{"case":"first","passed":false}'}
        self.assertFalse(runner.selector_result('first',suite))
        self.assertIsNone(runner.selector_result('second',suite))

    def test_later_success_never_erases_original_case_failure(self):
        suite={'passed':True,'case_ids':['first'],'output':'{"case":"first","passed":false}\n'
               '{"case":"first","passed":true}'}
        self.assertIs(runner.selector_result('first',suite),False)
        suite['output']='test_first (owned.Tests) ... ok\nFAIL: test_first (owned.Tests)\n'
        self.assertIs(runner.selector_result('test_first',suite),False)

    def test_interleaved_receipts_require_unique_complete_verbose_run(self):
        output = ('test_first (__main__.A.test_first) ... {"event":"tool.start"}\nok\n'
                  'test_next (__main__.A.test_next) ... ok\nRan 2 tests in 0.24s\n\nOK\n')
        case = dict(passed=True, returncode=0, timed_out=False, output_complete=True, output=output,
                    case_ids=['first','next'])
        read = runner.interleaved_unittest_receipts
        case['interleaved_receipts'] = read(case)
        self.assertEqual(case['interleaved_receipts'], {'test_first':{'start_line':1,'ok_line':2}})
        self.assertTrue(runner.selector_result('test_first',case))
        self.assertIsNone(runner.selector_result('test_absent',case))
        for change in (dict(returncode=1),dict(timed_out=True),dict(output_complete=False),dict(passed=False)):
            self.assertFalse(read(dict(case, **change)))
        for bad in (output.replace('Ran 2','Ran 3'),output.replace('test_next','test_first'),
                    output.replace('\nok\n','\n'),output.replace('\nok\n','\nok\nok\n'),
                    output.replace('\nok\n','\nskipped "disabled"\nok\n'),output+'OK\n'):
            self.assertFalse(read(dict(case, output=bad)))
        case['output'] += 'FAIL: test_first (__main__.A.test_first)\n'
        self.assertFalse(runner.selector_result('test_first',case))

    def test_shared_suite_success_does_not_prove_unobserved_selector_ran(self):
        suite={'passed':True,'case_ids':['first','second'],'output':'{"case":"first","passed":true}'}
        self.assertIsNone(runner.selector_result('second',suite))

    def test_skipped_selector_is_not_business_success(self):
        suite={'passed':True,'case_ids':['first'],'output':'test_first (owned.Tests) ... skipped "disabled"'}
        self.assertIsNone(runner.selector_result('test_first',suite))

    def test_noisy_process_finishes_without_unbounded_capture(self):
        result=runner.capture([sys.executable,'-c',
            "import sys; print('BEGIN', flush=True); sys.stdout.write('x'*2000000); print('END', flush=True)"],
            os.environ.copy(),timeout=5,output_limit=4096)
        self.assertEqual(result['returncode'],0)
        self.assertFalse(result['timed_out'])
        self.assertFalse(result['output_complete'])
        self.assertGreater(result['output_bytes'],2000000)
        self.assertLess(len(result['output']),4200)
        self.assertTrue(result['output'].startswith('BEGIN'))
        self.assertTrue(result['output'].endswith('END\n'))

    def test_blocked_subprocess_has_finite_deadline_and_preserves_original_output(self):
        result=runner.capture([sys.executable,'-c',
            "import time; print('original-task-identity', flush=True); time.sleep(30)"],
            os.environ.copy(),timeout=.2,output_limit=4096)
        self.assertTrue(result['timed_out'])
        self.assertFalse(result['output_complete'])
        self.assertNotEqual(result['returncode'],0)
        self.assertIn('original-task-identity',result['output'])

    def test_descendant_holding_output_pipe_is_also_bounded(self):
        result=runner.capture([sys.executable,'-c',
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); print('child-started', flush=True)"],
            os.environ.copy(),timeout=.2,output_limit=4096)
        self.assertTrue(result['timed_out'])
        self.assertFalse(result['output_complete'])
        self.assertIn('child-started',result['output'])

    def test_admission_wait_preserves_original_approval_and_request(self):
        case={'cid':'owned','lease':'lease','tid':'turn'}
        args={'approval_id':'original','shot_ids':['shot_01']}
        with patch.object(material_cases.media,'submit',side_effect=[Overloaded(),{'job_id':'accepted'}]) as submit, patch.object(material_cases.time,'sleep'):
            self.assertEqual(material_cases.submit_when_admitted(case,'run',args),{'job_id':'accepted'})
        self.assertEqual(submit.call_count,2)
        self.assertEqual(submit.call_args_list[0],submit.call_args_list[1])
        self.assertEqual(args['approval_id'],'original')

    def test_unknown_submission_outcome_is_never_replayed(self):
        case={'cid':'owned','lease':'lease','tid':'turn'}
        with patch.object(material_cases.media,'submit',side_effect=TimeoutError('unknown')) as submit:
            with self.assertRaises(TimeoutError):material_cases.submit_when_admitted(case,'run',{'approval_id':'original'})
        self.assertEqual(submit.call_count,1)


class RealUserTerminalWait(unittest.TestCase):
    def check_terminal(self, statuses):
        queries=[]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.reply(202,{'turn_id':'b'*32})
            def do_GET(self):
                if self.path.endswith('/activity'):
                    self.reply(200,{'running':False,'queued':False})
                else:
                    queries.append(self.path)
                    self.reply(200,{'status':statuses[min(len(queries)-1,len(statuses)-1)]})
            def reply(self,status,value):
                self.send_response(status);self.end_headers();self.wfile.write(json.dumps(value).encode())
            def log_message(self,*args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        previous=user_cases.BASE
        try:
            user_cases.BASE='http://127.0.0.1:'+str(server.server_port)
            client=user_cases.Client();client.cid='a'*32
            client.message('owned test','owned-request');client.wait_idle(timeout=8)
            self.assertTrue(all(path.endswith('/turns/'+'b'*32) for path in queries))
            return len(queries)
        finally:
            user_cases.BASE=previous;server.shutdown();server.server_close();thread.join(2)

    def test_immediate_cancellation_does_not_require_observing_running(self):
        self.assertEqual(self.check_terminal(['cancelled']),2)

    def test_idle_activity_does_not_override_original_running_turn(self):
        self.assertEqual(self.check_terminal(['running','completed']),3)


if __name__=='__main__':unittest.main()
