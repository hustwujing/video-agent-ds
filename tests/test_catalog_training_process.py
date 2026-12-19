"""Real training processes: resource limits, cancellation and parent-death cleanup."""
import ctypes
import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from shared import process
from shared.catalog_encoder import Encoder
from shared.catalog_training import Spool
from shared.db import LeaseLost

ROOT=Path(__file__).resolve().parents[1]


class TrainingProcess(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='catalog-process-')))
        self.path=self.root/'training.sqlite';self.output=self.root/'encoder.json'
        spool=Spool(self.path)
        try:
            for index in range(32):
                spool.add({'entity_type':'blueprint','id':str(index),
                    'title':'森林散步' if index%2 else '城市赛车','summary':'两人穿过树林。' if index%2 else '跑车驶过街道。'})
            spool.commit()
        finally:spool.close()
        self.env={**os.environ,'PYTHONPATH':str(ROOT),'TMPDIR':str(self.root),'SQLITE_TMPDIR':str(self.root),
            'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1'}

    def command(self):
        return [sys.executable,'-m','shared.catalog_training',str(os.getpid()),str(self.path),str(self.output)]

    def lock(self):
        connection=sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        connection.execute('BEGIN EXCLUSIVE')
        return connection

    def test_real_training_emits_valid_frozen_model_and_no_corpus(self):
        result=process.run(self.command(),env=self.env,cwd=ROOT,timeout=10,
            on_stderr=lambda _:None,output_limit=65536)
        self.assertEqual(result.returncode,0,result.stderr.decode()[:1000])
        raw=self.output.read_bytes();encoder=Encoder.from_bytes(raw)
        self.assertEqual(json.loads(result.stdout)['bytes'],len(raw))
        self.assertEqual(encoder.counts['blueprint'],32)
        self.assertEqual(len(encoder.query('森林散步')['lsa']),24)
        self.assertNotIn('semantic_rows',raw.decode())

    def test_spool_initialization_failure_closes_original_sqlite_connection(self):
        path=self.root/'invalid-schema.sqlite'
        with sqlite3.connect(path) as connection:
            connection.execute('CREATE TABLE semantic_terms(unrelated TEXT)')
        connection.close()
        opened=[];actual=sqlite3.connect
        def connect(*args,**kwargs):
            result=actual(*args,**kwargs);opened.append(result);return result
        with patch('shared.catalog_training.sqlite3.connect',side_effect=connect):
            with self.assertRaises(sqlite3.OperationalError):Spool(path)
        self.assertEqual(len(opened),1)
        with self.assertRaisesRegex(sqlite3.ProgrammingError,'closed'):
            opened[0].execute('SELECT 1')

    def test_wall_clock_and_lease_cancellation_reap_blocked_training(self):
        lock=self.lock();actual=subprocess.Popen
        for cancel in (False,True):
            with self.subTest(cancel=cancel):
                children=[]
                def started(*args,**kwargs):
                    child=actual(*args,**kwargs);children.append(child);return child
                began=monotonic()
                def check():
                    if monotonic()-began>.3:raise LeaseLost()
                with patch.object(process.subprocess,'Popen',side_effect=started):
                    with self.assertRaises(LeaseLost if cancel else subprocess.TimeoutExpired):
                        process.run(self.command(),env=self.env,cwd=ROOT,timeout=.8,
                            check=check if cancel else None,on_stderr=lambda _:None,output_limit=65536)
                self.assertLess(monotonic()-began,3)
                self.assertEqual(len(children),1)
                self.assertIsNotNone(children[0].poll())
                self.assertFalse(self.output.exists())
        lock.rollback()

    def test_limits_are_armed_and_parent_death_kills_original_child(self):
        # Adopt this test's orphan so even PID 1 implementations that do not
        # reap children cannot retain a zombie from the failure injection.
        libc=ctypes.CDLL(None,use_errno=True);previous=ctypes.c_int()
        self.assertEqual(libc.prctl(37,ctypes.byref(previous),0,0,0),0)
        self.assertEqual(libc.prctl(36,1,0,0,0),0)
        parent=None;child=None;reaped=False
        script='''import os,sqlite3,subprocess,sys,time
lock=sqlite3.connect(sys.argv[1]);lock.execute('BEGIN EXCLUSIVE')
child=subprocess.Popen([sys.executable,'-m','shared.catalog_training',str(os.getpid()),sys.argv[1],sys.argv[2]],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
print(child.pid,flush=True)
time.sleep(20)
'''
        try:
            parent=subprocess.Popen([sys.executable,'-c',script,str(self.path),str(self.output)],
                env=self.env,cwd=ROOT,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            self.assertTrue(select.select([parent.stdout],[],[],3)[0])
            child=int(parent.stdout.readline())
            deadline=monotonic()+3
            while monotonic()<deadline:
                limits=Path(f'/proc/{child}/limits').read_text()
                if any(line.startswith('Max address space') and '1073741824' in line for line in limits.splitlines()):break
                sleep(.02)
            else:self.fail('training resource limits were not armed')
            self.assertTrue(any(line.startswith('Max open files') and line.split()[3:5]==['64','64']
                                for line in limits.splitlines()),limits)
            parent.kill();parent.wait(timeout=3)
            deadline=monotonic()+3
            while monotonic()<deadline:
                got,status=os.waitpid(child,os.WNOHANG)
                if got:
                    reaped=True
                    self.assertEqual(os.waitstatus_to_exitcode(status),-9)
                    break
                sleep(.02)
            self.assertTrue(reaped,'training survived its owning parent')
            self.assertFalse(self.output.exists())
        finally:
            if parent:
                if parent.poll() is None:parent.kill();parent.wait(timeout=3)
                parent.stdout.close();parent.stderr.close()
            if child and not reaped:
                try:os.kill(child,9)
                except ProcessLookupError:pass
                try:os.waitpid(child,0)
                except ChildProcessError:pass
            libc.prctl(36,previous.value,0,0,0)


if __name__=='__main__':unittest.main()
