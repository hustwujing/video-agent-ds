"""Bounded activity and explicitly public Agent reports, never raw model text."""
import re

KINDS={'model','execute','read','write'}
IDENTITY=re.compile(r'[A-Za-z0-9_.:-]{1,96}')
MAX_MS=24*60*60*1000
REPORT_LIMIT=48
REPORT_CHARS=160
REPORT_INTERVAL=5
_PRIVATE_REPORT=re.compile(
    r'://|[/\\](?:workspace|data\d*|home|tmp|etc)[/\\]|[A-Za-z]:\\|```'
    r'|\b(?:authorization|bearer|password|secret|credential|api[_ -]?key|access[_ -]?token)\b'
    r'|\b(?:run_id|task_id|execution_id|upload_id|asset_id|capability_hash)\b'
    r'|\b[a-f0-9]{32,64}\b|\{(?:template-repository|conversation-workspace)\}', re.I)


def report_text(value):
    if not isinstance(value,str) or not 1<=len(value)<=REPORT_CHARS:return None
    if any(ord(char)<32 and char not in '\n\r\t' for char in value):return None
    text=' '.join(value.split())
    return text if text and not _PRIVATE_REPORT.search(text) else None


def reports(value):
    if not isinstance(value,list):return []
    result=[]
    for row in value[-3:]:
        if not isinstance(row,dict):continue
        identity=row.get('id');elapsed=row.get('elapsed_ms');text=report_text(row.get('text'))
        if (type(identity) is not int or not 1<=identity<=REPORT_LIMIT or type(elapsed) is not int
                or not 0<=elapsed<=MAX_MS or not text):continue
        if result and identity<=result[-1]['id']:continue
        result.append({'id':identity,'text':text,'elapsed_ms':elapsed})
    return result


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
            'recent':[clean for row in recent[-3:] if (clean:=item(row)) is not None],
            'reports':reports(value.get('reports'))}
