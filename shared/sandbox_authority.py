"""Model scopes are issued/revoked with task lifecycle transactions."""
from hashlib import sha256
import re
from . import db


def revoke(cur,job_id):
    cur.execute('UPDATE sandbox_agent_jobs SET capability_hash=NULL,auth_expires_at=NULL WHERE job_id=%s AND is_deleted=0',(job_id,))


def bind(cur,row,request,revision):
    # The locked task row, never sandbox-controlled input JSON, defines scope.
    spec=db.decode(row['payload']) or {}
    if (row['kind']!='agent_edit' or row['status']!='running' or row['cancel_requested']
            or not row['sandbox_id'] or not row['execution_deadline']):
        raise db.LeaseLost()
    if request.get('harness')!=spec.get('harness') or request.get('model')!=spec.get('model'):
        raise ValueError('Sandbox execution scope does not match its task')
    token=request['capability']
    if not re.fullmatch(r'[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}',token) or token.split('.')[:2]!=[row['id'],request['execution_id']]:
        raise ValueError('Sandbox capability does not match its execution')
    cur.execute('UPDATE sandbox_agent_jobs SET execution_id=%s,capability_hash=%s,auth_harness=%s,auth_model=%s,auth_expires_at=%s,conversation_id=COALESCE(conversation_id,%s),last_issue=NULL '
                'WHERE job_id=%s AND execution_revision=%s AND execution_id IS NULL AND is_deleted=0',
                (request['execution_id'],sha256(request['capability'].encode()).hexdigest(),spec['harness'],spec['model'],row['execution_deadline'],row['conversation_id'],row['id'],revision))
    if not cur.rowcount:raise db.LeaseLost()
