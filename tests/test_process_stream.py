"""Forward child diagnostics promptly without losing process cancellation or bounds."""
import os
from pathlib import Path
import subprocess,sys,tempfile,time,unittest
from shared import process
from shared.settings import DATA


class Forwarding(unittest.TestCase):
    def test_supervised_leaf_inherits_group_and_enforces_both_budgets(self):
        result = process.run_child([sys.executable, '-c', 'import os;print(os.getpgrp())'],
                                   timeout=3, output_limit=1024)
        self.assertEqual(int(result.stdout), os.getpgrp())
        with self.assertRaises(process.OutputLimitExceeded):
            process.run_child([sys.executable, '-c', 'import sys;sys.stderr.write("x"*2048)'],
                              timeout=3, output_limit=1024)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.run_child([sys.executable, '-c', 'import time;time.sleep(10)'],
                              timeout=.2, output_limit=1024)

    def test_media_cli_cancellation_reaps_real_ffmpeg_in_its_original_group(self):
        worker = """
from shared import process
process.run_child(['ffmpeg','-v','error','-re','-f','lavfi','-i','sine=duration=12',
                   '-f','null','-'], timeout=15, output_limit=65536)
"""
        children = []
        def cancel_when_ffmpeg_starts(line):
            if line.startswith(b"worker="):
                pid = int(line.split(b"=")[1])
                children.append(pid)

        def check():
            if not children:
                return
            pid = children[0]
            child_list = Path(f'/proc/{pid}/task/{pid}/children')
            for child in child_list.read_text().split():
                if Path(f"/proc/{child}/comm").read_text().strip() == "ffmpeg":
                    self.assertEqual(os.getpgid(int(child)), pid)
                    children.append(int(child))
                    raise RuntimeError("lease lost")

        script = "import os,sys;print('worker='+str(os.getpid()),file=sys.stderr,flush=True)\n" + worker
        with self.assertRaisesRegex(RuntimeError, "lease lost"):
            process.run([sys.executable, "-c", script], timeout=5, check=check,
                        on_stderr=cancel_when_ffmpeg_starts, output_limit=65536)
        self.assertEqual(len(children), 2)
        for pid in children:
            for _ in range(50):
                stat = Path(f'/proc/{pid}/stat')
                if not stat.exists() or stat.read_text().rsplit(')', 1)[1].split()[0] == 'Z':
                    break
                time.sleep(.02)
            else:
                self.fail("media child survived loss of its CLI lease")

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
