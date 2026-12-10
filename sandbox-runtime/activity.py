"""Cross-process notices for actual tool execution, without command contents."""
import json
import os
from pathlib import Path
import time
import uuid


def notice(identity,kind,status):
    path=os.getenv('XIAOBAI_TASK_ACTIVITY')
    if not path:return
    try:
        value={'id':identity,'kind':kind,'status':status,'observed_ms':int(time.time()*1000)}
        with Path(path).open('a',encoding='utf-8') as sink:sink.write(json.dumps(value)+'\n')
    except OSError:pass  # Observation cannot stop the user's operation.


def begin(kind='execute'):
    identity=uuid.uuid4().hex;notice(identity,kind,'started');return identity


def finish(identity,kind='execute'):notice(identity,kind,'finished')
