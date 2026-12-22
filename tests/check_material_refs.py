"""Transactional X/Y exact-version and self-contained reference protocol check."""

from unittest.mock import patch

from shared import db,materials


class RolledBack(Exception):pass


def descriptor(slug,title):
    return {'kind':'character','slug':slug,'entity_id':slug,'title':title,'description':'protocol test','tags':['测试'],
            'readiness':'ready','metadata':{'pack_id':slug,'canonical_name':title,'entry_type':'单角色','aliases':[title],
                                           'visual_domain':'测试','retrieval':{'trigger_scenarios':['测试角色'],'tags':['测试']}},
            'package_ref':{'storage':'bos','prefix':materials.library_prefix(),'sha256':'0'*64,'size':1},'preview_ref':None,
            'file_index':[],'file_count':0,'size_bytes':0}


def main():
    uid,cid_a,cid_b=db.ident(),db.ident(),db.ident();turn_a,turn_b,turn_c,media_id=[db.ident() for _ in range(4)];slug='char_protocol_'+db.ident()[:10];created=None
    try:
        with patch.dict('os.environ',{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}),db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'material-protocol-'+uid[:8]))
            for cid in (cid_a,cid_b):cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'material protocol',%s)",(cid,uid,cid))
            for cid,tid in ((cid_a,turn_a),(cid_a,turn_b),(cid_b,turn_c)):
                cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload) VALUES(%s,%s,%s,%s,'user','{}')",(tid,cid,uid,tid))
            revision=materials.lock_state(cur)+1;created=materials.publish_item(descriptor(slug,'版本 X'),uid,cur=cur,revision=revision);materials.record_release(cur,revision)
            cur.execute('SELECT id,current_version FROM material_items WHERE item_key=%s',(created['id'],));item=cur.fetchone();assert item['current_version']==1
            assert materials.pin_current(cur,cid_a,'turn',turn_a,item['id'])['bound_version']==1
            revision+=1;materials.publish_item(descriptor(slug,'版本 Y'),uid,cur=cur,revision=revision);materials.record_release(cur,revision)
            assert materials.pin_current(cur,cid_a,'turn',turn_b,item['id'])['bound_version']==1,'old conversation silently upgraded X to Y'
            assert materials.pin_current(cur,cid_b,'turn',turn_c,item['id'])['bound_version']==2,'new conversation did not discover Y'
            materials.inherit(cur,'turn',turn_b,'media',media_id,cid_a)
            cur.execute("SELECT DISTINCT conversation_id,item_version FROM material_task_refs WHERE task_id IN (%s,%s,%s,%s) AND item_id=%s AND active=1 ORDER BY item_version",
                        (turn_a,turn_b,turn_c,media_id,item['id']));refs=cur.fetchall()
            assert {(row['conversation_id'],row['item_version']) for row in refs}=={(cid_a,1),(cid_b,2)}
            materials.release(cur,'turn',turn_b);materials.release(cur,'media',media_id)
            cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s AND item_version=1',(item['id'],));usage=cur.fetchone()
            assert usage['active_count']==1 and usage['retained_count']==1
            cur.execute('SELECT conversation_id FROM material_task_refs WHERE task_id=%s',(turn_a,));assert cur.fetchone()['conversation_id']==cid_a
            raise RolledBack()
    except RolledBack:pass
    with db.tx() as cur:
        cur.execute('SELECT 1 FROM material_items WHERE item_key=%s',(created['id'],));assert not cur.fetchone(),'verification transaction was not rolled back'
    print('PASS: X stays bound, new conversation sees Y, handoff copies exact refs, counters release, refs carry conversation_id')


if __name__=='__main__':main()
