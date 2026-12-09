"""Forward child diagnostics promptly without losing process cancellation or bounds."""
import os
from pathlib import Path
import subprocess,sys,tempfile,time,unittest
from shared import process
from shared.settings import DATA


class Forwarding(unittest.TestCase):
    def test_stderr_is_forwarded_before_process_finishes(self):
        received=[]
        start=time.monotonic()
        result=process.run([sys.executable,'-u','-c',"import sys,time;print('phase-start',file=sys.stderr);time.sleep(.2);print('done')"],timeout=2,on_stderr=lambda line:received.append((line,time.monotonic())),output_limit=65536)
        self.assertEqual(received[0][0],b'phase-start');self.assertLess(received[0][1]-start,.18)
        self.assertGreater(time.monotonic()-received[0][1],.15)
        self.assertEqual(result.stdout.strip(),b'done');self.assertIn(b'phase-start',result.stderr)

    def test_unterminated_line_is_forwarded_at_eof(self):
        received=[]
        result=process.run([sys.executable,'-c',"import sys;sys.stderr.write('last-line');print('ok')"],timeout=2,on_stderr=received.append,output_limit=65536)
        self.assertEqual(received,[b'last-line']);self.assertEqual(result.returncode,0)

    def test_output_budget_covers_both_pipes(self):
        with self.assertRaises(process.OutputLimitExceeded):
            process.run([sys.executable,'-c',"import sys;sys.stdout.write('x'*50000);sys.stdout.flush();sys.stderr.write('y'*50000)"],timeout=2,on_stderr=lambda line:None,output_limit=65536)

    def test_timeout_and_cancellation_terminate_the_process_group(self):
        for cancelled in (False,True):
            with tempfile.TemporaryDirectory(dir=DATA/'tmp') as root:
                pidfile=Path(root)/'pids'
                script="import os,sys,subprocess,time;child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);open(sys.argv[1],'w').write(str(os.getpid())+' '+str(child.pid));print('ready',file=sys.stderr,flush=True);time.sleep(30)"
                start=time.monotonic()
                def check():
                    if cancelled and time.monotonic()-start>.1:raise RuntimeError('cancelled')
                with self.assertRaises(RuntimeError if cancelled else subprocess.TimeoutExpired):
                    process.run([sys.executable,'-u','-c',script,str(pidfile)],timeout=.7 if cancelled else .15,check=check if cancelled else None,on_stderr=lambda line:None,output_limit=65536)
                for pid in map(int,pidfile.read_text().split()):
                    for _ in range(20):
                        path=Path(f'/proc/{pid}/stat')
                        if not path.exists() or path.read_text().rsplit(')',1)[1].split()[0]=='Z':break
                        time.sleep(.01)
                    else:self.fail('child survived cancellation/timeout')


if __name__=='__main__':unittest.main()
