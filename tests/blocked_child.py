"""Stall only the object operation inside a real isolated Python child."""
import subprocess
from unittest.mock import patch

_SCRIPT = '''
import os,runpy,sys,time
from pathlib import Path
from shared.objects import ObjectStore
module,marker,operation=sys.argv[1:4]
sys.argv=[module]+sys.argv[4:]
def block(self, value, *args, **kwargs):
    with Path(marker).open('a') as output:
        print(self.key(value) if isinstance(value,dict) else 'put',file=output)
    if operation=='iter_bytes':
        for _ in range(80):
            yield b'a'
            time.sleep(.1)
    else:
        time.sleep(10)
def stalled(self, value, *args, **kwargs):
    next(block(self,value,*args,**kwargs),None)
setattr(ObjectStore,operation,block if operation=='iter_bytes' else stalled)
runpy.run_module(module,run_name='__main__')
'''


def stall(test, marker, operation):
    children = []
    popen = subprocess.Popen
    def tracked(args, **kwargs):
        assert args[1]=='-m' and args[2].startswith('shared.')
        proc = popen([args[0],'-c',_SCRIPT,args[2],str(marker),operation,*args[3:]],**kwargs)
        children.append(proc)
        return proc
    test.enterContext(patch('shared.process.subprocess.Popen',side_effect=tracked))
    return children
