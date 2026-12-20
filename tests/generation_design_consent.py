"""Exercise authenticated-text confirmation semantics inside an owned artificial lease.

The stage fixture reads the appended message itself. This does not assert HTTP,
a native model session or visual quality. The video still needs a fresh approval.
"""
from shared import db, design_reviews, director_inbox, turns
from shared.business import checked_id


def require(ok):
    if not ok:
        raise RuntimeError('Original owned design review does not match the verified image')


def review(flow, manifest):
    case, report = flow.case, flow.report
    require(flow.name == 'image_then_video' and 'design_receipt' not in report)
    image, = report['jobs']
    require(image['domain'] == 'image' and image['state'] == 'completed'
            and image['budget_verified_completed'] and image['artifacts'])
    target, = image['selected']
    cid, rid = case['cid'], report['run_id']
    text = '[引用素材：参考图（' + checked_id(target) + '）]确认采用参考图'
    intent = dict(request_id=db.ident(), target=target, job_id=image['job_id'])
    report['design_receipt'] = intent
    flow.save()
    with db.tx() as cur:
        turns.assert_running(cur, cid, case['tid'], case['lease'])
        row = db.fence(cur, cid, case['lease'])
        require(row['owner_id'] == case['uid'] and row['director_turn_id'] == case['tid']
                and row['active_run'] == rid and db.fingerprint(db.decode(row['workspace']) or {}) == db.fingerprint(manifest))
        cur.execute('SELECT username FROM accounts WHERE id=%s AND is_deleted=0', (case['uid'],))
        require(cur.fetchone() == {'username': 'real-material-' + case['uid'][:12]})
        option = [{'ref_token': 'design:' + target}]
        design = design_reviews.selected(cur, cid, rid, option)[target]
        require(design['state'] == 'pending' and design['source_job_id'] == image['job_id'])
        artifact, = image['artifacts']
        cur.execute('SELECT object_ref FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                    (artifact['id'], cid))
        asset = cur.fetchone()
        require(asset and design['object_ref'] and db.decode(asset['object_ref'])['sha256'] == design['object_ref']['sha256'])
        cur.execute("SELECT id,status FROM turns FORCE INDEX(ix_turn_inbox) WHERE conversation_id=%s "
                    "AND source='user' AND status IN ('running','queued') AND is_deleted=0 LIMIT 2", (cid,))
        require(list(cur.fetchall()) == [{'id': case['tid'], 'status': 'running'}])
        tid = db.enqueue(cur, cid, 'user:' + intent['request_id'], 'user', {'text': text})
        current = design_reviews.selected(cur, cid, rid, option)[target]
        require(current['state'] == 'confirmed' and current['content_hash'] == design['content_hash'])
        design_reviews.require_reviewed(cur, cid, rid)
    intent.update(turn_id=tid, content_hash=design['content_hash'])
    flow.save()
    conversation = {'id': cid, 'lease': case['lease'], 'owner_id': case['uid']}
    parent = {'id': case['tid']}
    child = director_inbox.reserve(conversation, parent)
    require(child and child['id'] == tid and not child['expired'] and db.decode(child['payload']) == {'text': text})
    director_inbox.acknowledge(conversation, parent, child)
    intent['read_by_stage_fixture'] = True
    flow.save()


def finish_review(cur, case, receipt):
    cur.execute("SELECT id,native_message_id,origin_turn_id,cancel_requested FROM turns FORCE INDEX(ix_turn_inbox) "
                "WHERE conversation_id=%s AND source='user' AND status='running' AND is_deleted=0 "
                "AND id<>%s LIMIT 2 FOR UPDATE", (case['cid'], case['tid']))
    tid = receipt['turn_id']
    require(receipt['read_by_stage_fixture'] and list(cur.fetchall()) == [
        dict(id=tid, native_message_id=tid, origin_turn_id=case['tid'], cancel_requested=None)])
    director_inbox.finish_attached(cur, case['cid'], case['tid'], 'completed')
