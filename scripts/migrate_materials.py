"""Add centralized material library tables without changing existing task data."""
from shared import db
from shared.settings import ROOT


def migrate():
    with db.tx() as cur:
        for statement in (ROOT/'shared/material_schema.sql').read_text().split(';'):
            if statement.strip():cur.execute(statement)
        cur.execute("SHOW COLUMNS FROM conversations LIKE 'library_revision'")
        if not cur.fetchone():cur.execute('ALTER TABLE conversations ADD COLUMN library_revision BIGINT NULL')
    print('Material library schema ready')


if __name__=='__main__':migrate()
