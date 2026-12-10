"""Local generation estimates and versions are committed once per upstream task."""
import os


def committed_result(item,kind):
    job=os.getenv('XIAOBAI_MEDIA_JOB_ID')
    takes=item.get('takes') or []
    if not job or not takes:return None
    matches=[t for t in takes if t.get('media_job_id')==job]
    if not matches:
        # Backward compatibility for checkpoints saved before job markers existed.
        from . import db
        with db.tx() as cur:
            cur.execute("SELECT task_id FROM provider_attempts WHERE job_id=%s AND item_id=%s AND state='completed' AND is_deleted=0",
                        (job,item.get('shot_id') if kind=='video' else item.get('design_id')))
            ids={r['task_id'] for r in cur.fetchall()}
        matches=[t for t in takes if t.get('task_id') in ids]
    if not matches:return None
    take=matches[-1]
    return {**take,('shot_id' if kind=='video' else 'design_id'):item.get('shot_id') if kind=='video' else item.get('design_id'),
            'status':'completed','model':take.get('model'),'attempts':[],'reused':True}


def reuse_completion(item,result):
    tid=result.get('task_id')
    existing=next((take for take in item.get('takes',[]) if tid and take.get('task_id')==tid),None)
    if existing:
        for key in ('local_path','result_url','version','model','route_used','duration_actual_sec'):
            if existing.get(key) is not None:result[key]=existing[key]
        result['reused']=True
        if os.getenv('XIAOBAI_MEDIA_JOB_ID'):existing['media_job_id']=os.environ['XIAOBAI_MEDIA_JOB_ID']
    return bool(result.get('reused'))


def reconcile_receipts(state,policy):
    rates=policy.get('credit_estimates',{})
    video_rate=int(rates.get('video_per_sec_by_resolution',{}).get(state.get('resolution'),75))
    image_cost=int(rates.get('image_per_task',25))
    removed=adjustment=0
    for group,kind in (('video_shots','video'),('design_image_stage','image')):
        for item in state.get(group,[]):
            takes=item.get('takes') or []
            active=item.get('active_take_index',len(takes)-1)
            selected={}
            for index,take in enumerate(takes):
                key=take.get('task_id') or ('unverified',index)
                if key not in selected or index==active:selected[key]=index
            keep=[];new_active=None
            for index,take in enumerate(takes):
                key=take.get('task_id') or ('unverified',index)
                if selected[key]==index:
                    if index==active:new_active=len(keep)
                    keep.append(take)
                else:
                    removed+=1
                    adjustment+=int(take.get('estimated_credits',image_cost if kind=='image' else round(float(item['duration_sec'])*video_rate)))
                    state.setdefault('receipt_replays',[]).append({'kind':kind,'item_id':item.get('shot_id') or item.get('design_id'),'take':take})
            if len(keep)!=len(takes):
                item['takes']=keep
                item['active_take_index']=new_active if new_active is not None else max(0,len(keep)-1)
    if removed:state['credits_spent']=max(0,int(state.get('credits_spent',0))-adjustment)
    state['credits_spent_basis']='local_estimate'
    return {'duplicate_receipts':removed,'estimated_credit_adjustment':adjustment,'estimated_credits':state.get('credits_spent',0)}
