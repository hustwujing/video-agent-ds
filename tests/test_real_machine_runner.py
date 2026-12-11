import unittest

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


if __name__=='__main__':unittest.main()
