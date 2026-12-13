"""Real SQL + Tools integration. Fixtures stay invisible inside one transaction."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from shared import conversation_deletion, db, media, sandbox_agents, task_inputs
from shared.errors import OperationError

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'dsh-worker'))
from tools import Tools


def main():
    uid,cid,tid,lease,aid,other=(db.ident() for _ in range(6))
    original=db.tx
    with tempfile.TemporaryDirectory() as directory, original() as cur:
        root=Path(directory);library=root/'library';library.mkdir();(library/'shared.bin').write_bytes(b'shared media')
        manifest={f'inputs/{i}.bin':{'size':4,'sha256':str(i)*64} for i in range(8)}
        context={'shots':[{'preferred_video':'{conversation-workspace}/'+p} for p in manifest],
                 'bgm_path':'{template-repository}/templates/shared.bin','tips':['legacy OUTPUT_PATH']}
        @contextmanager
        def borrowed():yield cur
        with patch('shared.db.tx',borrowed),patch.object(task_inputs,'current',return_value=library), \
             patch('shared.library_paths.current',return_value=library), \
             patch.dict('os.environ',{'XIAOBAI_SANDBOX_HARNESSES':'deepseek','XIAOBAI_SANDBOX_MODEL_DEEPSEEK':'fixture'}):
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'protocol-'+uid[:12]))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until,workspace) VALUES(%s,%s,'protocol fixture',%s,%s,NOW(6)+INTERVAL 1 HOUR,%s)",(cid,uid,cid,lease,db.encode(manifest)))
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'user','{}','running',c.owner_id FROM conversations c WHERE c.id=%s",(tid,cid,tid,cid))
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'private.bin','application/octet-stream',%s)",(aid,other,db.encode({'sha256':'a'*64,'size':4})))
            conversation={'id':cid,'lease':lease};turn={'id':tid}
            tools=Tools(conversation,turn,root,store=type('Store',(),{'hydrate':lambda *a,**k:None})())
            tools.request={'sandbox_harness':'deepseek'}
            with patch.object(tools,'cli',return_value=context),patch('shared.edit_runtime.profile',return_value={}):
                described=tools.call('edit_context',{})
            refs=described['inputs'];assert len({r['ref'] for r in refs})==9
            cur.execute('SELECT COUNT(*) n FROM media_jobs WHERE conversation_id=%s',(cid,));before=cur.fetchone()['n']
            bad=[{'title':'missing contract','instruction':'make film'},
                 {'title':'empty inputs','instruction':'use inputs','input_mode':'selected','result_mode':'files','expected_artifacts':['成片.mp4']},
                 {'title':'empty delivery','instruction':'deliver file','input_mode':'none','result_mode':'files'},
                 {'title':'foreign asset','instruction':'use it','input_mode':'selected','result_mode':'text','input_refs':[{'ref':'asset:'+aid}]}]
            for args in bad:
                try:tools.call('run_sandbox_task',args)
                except (ValueError,OperationError):pass
                else:raise AssertionError('invalid request accepted: '+args['title'])
            cur.execute('SELECT COUNT(*) n FROM media_jobs WHERE conversation_id=%s',(cid,));assert cur.fetchone()['n']==before
            submitted=tools.call('run_sandbox_task',{'title':'nine inputs','instruction':'verify selected bytes','input_mode':'selected','input_refs':refs,'result_mode':'files','expected_artifacts':['结果.json']})
            jid=submitted['job_id'];cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(jid,));spec=db.decode(cur.fetchone()['payload'])
            assert spec['protocol_version']==2 and spec['result_mode']=='files'
            assert spec['continue_after'] is True,'DSH sandbox work must resume the originating conversation by default'
            assert len(task_inputs.resolve(spec,cid,manifest))==9
            assert 'shots' not in spec and 'OUTPUT_PATH' not in json.dumps(spec)
            # The signed confirmation card, not a model-repeated shot list, is
            # authoritative. This also covers an intentionally empty phase scope.
            approval=db.ident();approved_run='r'*32
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) VALUES(%s,%s,%s,'smoke',%s,'approved','fixture',%s)",
                        (approval,cid,approved_run,approval,db.encode({'workspace':'fixture','shot_ids':[]})))
            normalized=tools.approved_generation_args(approved_run,{'approval_id':approval,'phase':'smoke','shot_ids':['shot_03']})
            assert normalized['shot_ids']==[]
            updated=sandbox_agents.update(cur,cid,tid,jid,'new output',[],['新结果.json'],extra={'input_refs':[refs[0]],'result_mode':'files'})
            replay=sandbox_agents.update(cur,cid,tid,jid,'new output',[],['新结果.json'],extra={'input_refs':[refs[0]],'result_mode':'files'})
            assert updated==replay and updated['revision']==1
            # An update with no new selectors must retain all earlier inputs.
            second_turn=db.ident()
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'user','{}','running',c.owner_id FROM conversations c WHERE c.id=%s",(second_turn,cid,second_turn,cid))
            retained=sandbox_agents.update(cur,cid,second_turn,jid,'keep existing inputs',[],extra={'input_refs':[]})
            assert retained['revision']==2
            cur.execute('SELECT payload FROM sandbox_agent_updates WHERE job_id=%s AND revision=2',(jid,))
            assert db.decode(cur.fetchone()['payload'])['input_mode']=='selected'
            invalid_turn=db.ident()
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,'user','{}','running',c.owner_id FROM conversations c WHERE c.id=%s",(invalid_turn,cid,invalid_turn,cid))
            try:sandbox_agents.update(cur,cid,invalid_turn,jid,'bad',[],[],extra={'result_mode':'files'})
            except ValueError:pass
            else:raise AssertionError('update removed required outputs')
            # Finish only this fixture through the real failure/public event path.
            with patch('shared.media_queue.recover_expired',return_value=False), \
                 patch('shared.media_queue.expired',return_value=[]), \
                 patch('shared.media_queue.candidate',return_value=[jid]):
                job=media.claim('editing',admission=True)
            assert job and job['id']==jid
            result={'code':'sandbox_task_blocked','message':'任务受阻：缺少依赖','task_status':'blocked','missing_inputs':['required audio']}
            # A failed attempt still observes the pending revision fence.
            assert media.finish(job,result=result,failed=True,revision=0)=='revision_pending'
            cur.execute('UPDATE sandbox_agent_jobs SET execution_revision=revision WHERE job_id=%s',(jid,))
            assert media.finish(job,result=result,failed=True,revision=2)=='failed'
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.failed' ORDER BY seq DESC LIMIT 1",(cid,))
            assert db.decode(cur.fetchone()['payload'])['result']['task_status']=='blocked'
            script_tools=Tools(conversation,{'id':second_turn},root,store=type('Store',(),{'hydrate':lambda *a,**k:None})())
            script_tools.request={}
            script=script_tools.call('run_edit_script',{'run_id':'run_fixture','language':'python','code':'print(1)','title':'native edit',
                'output_target':'report','expected_artifacts':[],'input_mode':'none'})
            cur.execute('SELECT kind,payload FROM media_jobs WHERE id=%s',(script['job_id'],));script_row=cur.fetchone();script_payload=db.decode(script_row['payload'])
            assert script_row['kind']=='edit_script' and script_payload['continue_after'] is True
            assert media.cancel(cur,cid,script['job_id'])=='cancelled'
            # Media completion creates callback turns which inherit exact
            # material refs. Release every fixture ref through the production
            # ref->usage order before hard-deleting this isolated fixture.
            for table in ('material_task_refs','conversation_material_refs'):
                cur.execute('SELECT id FROM '+table+' WHERE conversation_id=%s AND is_deleted=0 ORDER BY id',(cid,))
                ref_ids=[row['id'] for row in cur.fetchall()]
                if ref_ids:conversation_deletion._release_material_batch(cur,table,ref_ids)
                cur.execute('DELETE FROM '+table+' WHERE conversation_id=%s',(cid,))
            cur.execute('DELETE FROM sandbox_agent_updates WHERE job_id=%s',(jid,))
            cur.execute('DELETE FROM sandbox_agent_jobs WHERE job_id=%s',(jid,))
            cur.execute('DELETE FROM approvals WHERE conversation_id=%s',(cid,))
            cur.execute('DELETE FROM media_job_queue WHERE job_id IN (%s,%s)',(jid,script['job_id']))
            for table in ('conversation_events','media_jobs','turns'):
                cur.execute('DELETE FROM '+table+' WHERE conversation_id=%s',(cid,))
            cur.execute('DELETE FROM assets WHERE id=%s',(aid,))
            cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
            cur.execute('DELETE FROM media_owner_queue WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM media_owner_usage WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM accounts WHERE id=%s',(uid,))
    print('PASS: task refs, sandbox contract, approval scope, update fencing, blocked terminal event, native edit-script routing and continuation')


if __name__=='__main__':main()
