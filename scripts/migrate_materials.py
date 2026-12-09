"""Add centralized material library tables without changing existing task data."""
from shared import db
from shared.settings import ROOT


def migrate():
    with db.tx() as cur:
        for statement in (ROOT/'shared/material_schema.sql').read_text().split(';'):
            if statement.strip():cur.execute(statement)
        cur.execute("SHOW COLUMNS FROM conversations LIKE 'library_revision'")
        if not cur.fetchone():cur.execute('ALTER TABLE conversations ADD COLUMN library_revision BIGINT NULL')
        for name,definition in (('created_by_name',"VARCHAR(64) NOT NULL DEFAULT '系统迁入'"),('last_uploaded_by',"VARCHAR(64) NOT NULL DEFAULT '系统迁入'")):
            cur.execute('SHOW COLUMNS FROM material_items LIKE %s',(name,))
            if not cur.fetchone():cur.execute('ALTER TABLE material_items ADD COLUMN '+name+' '+definition)
        for name,definition in (('service',"VARCHAR(24) NOT NULL DEFAULT ''"),('pid','INT NULL'),('state',"VARCHAR(24) NOT NULL DEFAULT 'ready'")):
            cur.execute('SHOW COLUMNS FROM material_sync_status LIKE %s',(name,))
            if not cur.fetchone():cur.execute('ALTER TABLE material_sync_status ADD COLUMN '+name+' '+definition)
        cur.execute("UPDATE material_items m JOIN accounts a ON a.id=m.owner_id SET m.created_by_name=a.username,m.last_uploaded_by=a.username WHERE m.created_by_name='系统迁入'")
        cur.execute("INSERT INTO material_upload_history(id,item_id,actor_id,actor_name,revision,action,package_ref,created_at) "
                    "SELECT REPLACE(UUID(),'-',''),m.id,m.owner_id,m.created_by_name,m.revision,IF(m.owner_id IS NULL,'import','upload'),m.package_ref,m.created_at "
                    "FROM material_items m WHERE NOT EXISTS(SELECT 1 FROM material_upload_history h WHERE h.item_id=m.id)")
    print('Material library schema ready')


if __name__=='__main__':migrate()
