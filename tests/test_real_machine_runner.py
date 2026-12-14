import unittest
from unittest.mock import patch
import json
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

import run_real_user_chaos_matrix as user_cases
import run_real_material_shoot as material_cases
from shared.admission import Overloaded

from scripts import run_real_machine_cases as runner


class RealMachineRunner(unittest.TestCase):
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
                self.reply(202,{'turn_id':'owned-turn'})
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
            client=user_cases.Client();client.cid='owned-conversation'
            client.message('owned test','owned-request');client.wait_idle(timeout=8)
            self.assertTrue(all(path.endswith('/turns/owned-turn') for path in queries))
            return len(queries)
        finally:
            user_cases.BASE=previous;server.shutdown();server.server_close();thread.join(2)

    def test_immediate_cancellation_does_not_require_observing_running(self):
        self.assertEqual(self.check_terminal(['cancelled']),2)

    def test_idle_activity_does_not_override_original_running_turn(self):
        self.assertEqual(self.check_terminal(['running','completed']),3)


if __name__=='__main__':unittest.main()
