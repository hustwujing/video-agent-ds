"""Read the published discovery notice in Chromium using only the owned live session."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

from shared import db
from shared.process import run


def notices(client):
    with db.tx() as cur:
        cur.execute("SELECT id,kind,status,CASE WHEN OCTET_LENGTH(result)<=524288 THEN result END AS result "
                    "FROM media_jobs WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 6",
                    (client.cid,))
        rows = cur.fetchall()
    if not 1 <= len(rows) <= 5:
        raise ValueError('Missing or excessive original discovery jobs')
    items = []
    for row in rows:
        if row['kind'] not in ('reference_discover','image_search') or row['status'] != 'completed':
            raise ValueError('Expected only completed search jobs')
        result = db.decode(row['result'])
        if (not isinstance(result, dict) or type(result.get('partial_result')) is not bool
                or type(result.get('warning_count')) is not int or result['warning_count'] < 0
                or bool(result['warning_count']) != result['partial_result']):
            raise ValueError('Missing original search result')
        if result['partial_result']:
            message = result.get('user_message')
            if (not isinstance(message, str) or not 1 <= len(message) <= 1200
                    or not all(s in message for s in ('上传素材', '参考链接'))
                    or not any(s in message for s in ('不能据此判断', '可能不完整'))
                    or result.get('video_candidates') and '从已返回的视频中选择参考' not in message
                    or not result.get('warnings')
                    or any(w.get('reason') == 'verification_required' for w in result['warnings'])
                    and 'B 站要求额外验证' not in message):
                raise ValueError('Incomplete actionable search notice')
            items.append(dict(id=row['id'],message=message))
    return items


def check_notice(client):
    items = notices(client)
    if not items:
        return dict(observed=False)
    session, = [c.value for c in client.cookies if c.name == 'xiaobai_session']
    env = {k:os.environ[k] for k in ('PATH','NODE_PATH','CHROME_PATH')}
    with tempfile.TemporaryFile() as stream:
        stream.write(json.dumps(dict(cid=client.cid,sid=session,items=items)).encode())
        stream.seek(0)
        proc = run(['node',str(Path(__file__).with_name('real_discovery_notice.cjs'))],
                   env=env,stdin=stream,on_stderr=lambda _: None,output_limit=16384,
                   timeout=min(65, client.remaining()))
    if proc.returncode or len(proc.stdout)>16384:
        stage = proc.stderr.decode(errors='replace')
        if stage not in ('session','navigate','card','message','viewport','requests'):
            stage = 'browser'
        raise ValueError('Could not verify discovery notice at ' + stage)
    view = json.loads(proc.stdout)
    if (view['writes'] or view['errors'] or len(view['verdicts']) != len(items)
            or any(v['id'] != item['id'] or not v['visible']
                   or v['message_sha256'] != hashlib.sha256(item['message'].encode()).hexdigest()
                   for v,item in zip(view['verdicts'],items))):
        raise ValueError('Published search notice differs from original job or browser request scope')
    return dict(observed=True,**view)
