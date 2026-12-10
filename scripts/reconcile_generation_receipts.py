"""Review or repair duplicated local receipts; never submits upstream work or deletes files."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from shared import db
from shared.settings import ROOT,DATA
from shared.objects import ObjectStore
from shared.generation_receipts import reconcile_receipts


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('conversation');parser.add_argument('--apply',action='store_true');parser.add_argument('--backup',type=Path)
    args=parser.parse_args()
    with db.tx() as cur:
        cur.execute('SELECT workspace,active_run FROM conversations WHERE id=%s AND is_deleted=0',(args.conversation,));row=cur.fetchone()
        if not row:raise SystemExit('Conversation not found')
    manifest=db.decode(row['workspace']);name='runs/'+row['active_run']+'/run_state.json';store=ObjectStore()
    with tempfile.TemporaryDirectory(dir=DATA/'tmp') as temp:
        source=Path(temp)/'before.json';store.get(manifest[name],source);state=json.loads(source.read_text())
        # A task ID is not enough if downstream edits produced different bytes.
        for item in [*state.get('video_shots',[]),*state.get('design_image_stage',[])]:
            hashes={}
            for take in item.get('takes',[]):
                path=take.get('local_path') or '';key=path.removeprefix('{conversation-workspace}/');ref=manifest.get(key)
                if take.get('task_id') and ref:hashes.setdefault(take['task_id'],set()).add(ref['sha256'])
            if any(len(values)>1 for values in hashes.values()):raise SystemExit('Same receipt has different file content; manual review required')
        sys.path.insert(0,str(ROOT/'experiments/video-agent'))
        from core.loader import load_adapter_policy
        from core.orchestrator import _recompute_summary
        before=state.get('credits_spent',0);report=reconcile_receipts(state,load_adapter_policy())
        print(json.dumps({'before_estimate':before,**report,'actual_billing':'not_verified'},ensure_ascii=False))
        if not args.apply or not report['duplicate_receipts']:return
        if not args.backup:raise SystemExit('--backup required with --apply')
        args.backup.mkdir(parents=True,exist_ok=True)
        (args.backup/'run_state.before.json').write_bytes(source.read_bytes())
        (args.backup/'workspace.before.json').write_text(db.encode(manifest))
        _recompute_summary(state)
        target=Path(temp)/'after.json';target.write_text(json.dumps(state,ensure_ascii=False,indent=2))
        updated={**manifest,name:store.put(target)}
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(args.conversation,));current=cur.fetchone()
            if db.decode(current['workspace'])!=manifest:raise SystemExit('Conversation changed; refusing repair')
            for table in ('turns','media_jobs'):
                cur.execute("SELECT id FROM "+table+" WHERE conversation_id=%s AND is_deleted=0 AND status IN ('queued','running') LIMIT 1",(args.conversation,))
                if cur.fetchone():raise SystemExit('Active work exists; refusing repair')
            cur.execute("SELECT id FROM approvals WHERE conversation_id=%s AND is_deleted=0 AND status IN ('pending','approved') LIMIT 1",(args.conversation,))
            if cur.fetchone():raise SystemExit('Open approval exists; refusing repair')
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND is_deleted=0',(db.encode(updated),args.conversation))
            from shared.workspace_projection import replace as replace_workspace_projection
            replace_workspace_projection(cur,args.conversation,updated)
            db.event(cur,args.conversation,'plan.updated',{'run_id':row['active_run'],'action':'receipt_estimate_reconciled'})
        print('Applied local receipt repair; all files and old history preserved')


if __name__=='__main__':main()
