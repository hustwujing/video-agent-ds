"""Explicit consumed test consent, only for disposable SQL fixtures."""
from shared import db, generation_scope, generation_settings


def authorize(cur, job_id, targets, *, domain='video', phase='batch', run_id='fixture-run', state=None):
    cur.execute('SELECT DATABASE() AS name')
    if not cur.fetchone()['name'].startswith('xiaobai_claim_check_'):
        raise RuntimeError('Fixture consent is forbidden outside disposable test databases')
    cur.execute('SELECT conversation_id,owner_id FROM media_jobs WHERE id=%s',(job_id,))
    job = cur.fetchone()
    cid = job['conversation_id']
    settings = generation_settings.resolve(cur, {'id':cid, 'owner_id':job['owner_id']})
    if state is not None:state.setdefault('generation_settings', settings)
    prepared=generation_scope.prepare(state,{}) if state else {
        'run_id':run_id,'plan_version':1,'creative_hash':None,'design_reviews':{},
        'targets':{'scope_protocol':generation_scope.SCOPE_VERSION,'image':{},'video':{},'post':{'post':'0'*64}}}
    if state is None:prepared['targets'][domain]={name:db.fingerprint(name) for name in targets}
    if state is None:
        prepared['targets']['generation_settings'] = settings
        prepared['targets'].update(image_inputs=dict(prepared['targets']['image']),
                                   image_refs={name:{} for name in prepared['targets']['image']},video_inputs=dict(prepared['targets']['video']), video_parents={}, video_outputs={})
    run_id=prepared['run_id']
    frozen=generation_scope.freeze(prepared,domain,phase,list(targets))
    aid=db.ident()
    generation_scope.sync(cur,cid,prepared)
    cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope,status,consumed_job_id) "
                "VALUES(%s,%s,%s,%s,%s,'disposable test consent',%s,'consumed',%s)",
                (aid,cid,run_id,phase,aid,db.encode(frozen),job_id))
    cur.execute('UPDATE media_jobs SET run_id=%s,generation_domain=%s,payload=%s WHERE id=%s',
                (run_id,domain,db.encode({'approval_id':aid,'phase':phase,'shot_ids':list(targets),
                    **({'_generation_settings':frozen['generation_settings']} if domain in {'image','video'} else {})}),job_id))
    return frozen
