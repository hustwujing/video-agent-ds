"""Bounded public activity snapshots; never accept code, paths or model text."""
import re

KINDS={'model','execute','read','write'}
IDENTITY=re.compile(r'[A-Za-z0-9_.:-]{1,96}')
MAX_MS=24*60*60*1000


def item(value,*,active=False):
    if not isinstance(value,dict) or not isinstance(value.get('kind'),str) or value['kind'] not in KINDS:return None
    identity=value.get('id')
    if not isinstance(identity,str) or not IDENTITY.fullmatch(identity):return None
    key='elapsed_ms' if active else 'duration_ms'
    duration=value.get(key,0)
    if type(duration) is not int or not 0<=duration<=MAX_MS:return None
    return {'id':identity,'kind':value['kind'],key:duration}


def snapshot(value):
    if not isinstance(value,dict):return None
    operations=value.get('operations',0);responses=value.get('responses',0)
    if any(type(n) is not int or not 0<=n<=10000 for n in (operations,responses)):return None
    active=item(value.get('current'),active=True) if value.get('current') is not None else None
    if value.get('current') is not None and active is None:return None
    recent=value.get('recent',[])
    if not isinstance(recent,list):return None
    return {'operations':operations,'responses':responses,'current':active,
            'recent':[clean for row in recent[-3:] if (clean:=item(row)) is not None]}
