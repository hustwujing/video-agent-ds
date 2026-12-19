"""Offline derivation of pending image reviews; never infer historical consent."""
import re

from shared import db, maintenance, design_reviews, generation_scope
from shared.runtime_config import value

PROTOCOL='design_review_v1'
PAGE=50


def mark(state):
    maintenance.require_offline()
    if state not in {'building','ready'}:raise ValueError('Invalid design-review migration state')
    with db.tx() as cur:
        cur.execute('INSERT INTO runtime_protocol_state(protocol,state) VALUES(%s,%s) '
            'ON DUPLICATE KEY UPDATE state=VALUES(state),mtime=NOW(6)',(PROTOCOL,state))


def preserved_archive(state):
    # Same non-executable archive boundary as migrate_v6_source_data.
    return (state.get('schema_version') == 'video_agent.run_state/v1'
            and state.get('shooting_ruleset') is None and state.get('plan_version') is None)


def run(reader=None):
    maintenance.require_offline()
    if reader is None:
        from scripts.convert_storyboard_settings import Converter
        reader=Converter()
    after=0;converted=0;preserved=0
    while True:
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('SELECT id,conversation_id,path,is_deleted,'
                'CASE WHEN OCTET_LENGTH(object_ref)<=16384 THEN object_ref END AS object_ref '
                'FROM conversation_workspace_files FORCE INDEX(PRIMARY) WHERE id>%s ORDER BY id LIMIT %s',(after,PAGE))
            page=cur.fetchall()
        if not page:break
        after=page[-1]['id']
        archived=[]
        for row in page:
            matched=re.fullmatch(r'runs/([^/]+)/run_state\.json',row['path'])
            if row['is_deleted'] or not matched:continue
            # Explicit offline exception: one bounded parent manifest per plan,
            # released before object I/O, never PAGE full workspaces in memory.
            maintenance.require_offline()
            with db.connect() as connection,connection.cursor() as cur:
                cur.execute('SELECT CASE WHEN OCTET_LENGTH(workspace)<=%s THEN workspace END AS workspace '
                    'FROM conversations WHERE id=%s AND is_deleted=0 LIMIT 1',
                    (value('MEDIA_WORKSPACE_MANIFEST_BYTES'),row['conversation_id']))
                parent=cur.fetchone()
            if not parent:continue
            manifest=db.decode(parent['workspace'])
            from shared.media_workspace import bounded
            bounded(manifest)
            ref=db.decode(row['object_ref'])
            if manifest.get(row['path'])!=ref:raise RuntimeError('Original workspace projection differs; keep writers stopped')
            state=reader.get(ref)
            if state.get('run_id')!=matched[1]:raise RuntimeError('Original run identity differs; keep writers stopped')
            if preserved_archive(state):
                archived.append((row['conversation_id'], matched[1]))
                continue
            prepared=generation_scope.prepare(state,manifest)
            maintenance.require_offline()
            with db.tx() as cur:
                cur.execute('SELECT CASE WHEN OCTET_LENGTH(workspace)<=%s THEN workspace END AS workspace '
                    'FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',
                    (value('MEDIA_WORKSPACE_MANIFEST_BYTES'),row['conversation_id']))
                current=cur.fetchone()
                if not current or db.decode(current['workspace'])!=manifest:
                    raise RuntimeError('Original workspace changed; keep writers stopped')
                design_reviews.sync(cur,row['conversation_id'],matched[1],prepared['design_reviews'])
            converted+=1
        if archived:
            # At most PAGE exact (owner conversation, run) keys per offline batch.
            maintenance.require_offline()
            with db.connect() as connection,connection.cursor() as cur:
                cur.execute('SELECT 1 FROM generation_plans WHERE (conversation_id,run_id) IN %s '
                            'AND is_deleted=0 LIMIT 1', (archived,))
                if cur.fetchone():
                    raise RuntimeError('Archived run has a current generation plan; keep writers stopped')
            preserved+=len(archived)
    return {'plans':converted,'preserved_archives':preserved}
