"""Material detail must consume cache rows before reusing the SQL cursor."""
from contextlib import contextmanager
from datetime import datetime
import unittest
from unittest.mock import patch

from api import materials


class MaterialDetailCursor(unittest.TestCase):
    def test_cache_report_is_not_overwritten_by_sync_node_query(self):
        cached={'node':'process','state':'ready','last_access_at':datetime(2026,1,1),'error':None}
        class Cursor:
            rows=[]
            def execute(self,sql,args=None):
                if 'FROM material_process_cache_status' in sql:self.rows=[cached]
                elif 'COUNT(*) reported' in sql:self.rows=[{'reported':1,'ready':1,'errors':0}]
                elif 'FROM material_sync_status' in sql:self.rows=[{'node':'node','service':'api','pid':1,'state':'ready','revision':1,'checked_at':datetime(2026,1,1),'error':None}]
                elif 'FROM material_search_index_state' in sql:self.rows=[{'state':'ready'}]
                elif 'COUNT(*)' in sql:self.rows=[{'n':2}]
                else:raise AssertionError(sql)
            def fetchall(self):
                rows=self.rows;self.rows=[];return rows
            def fetchone(self):return self.rows.pop(0)
        @contextmanager
        def tx():yield Cursor()
        row={'row_id':1,'current_version':1,'revision':1,'owner_id':'owner','package_ref':{},'preview_ref':None,
             'created_at':datetime(2026,1,1),'updated_at':datetime(2026,1,1),'deleted_at':None}
        with patch.object(materials.db,'tx',tx),patch.object(materials,'item',return_value=row), \
             patch.object(materials.materials,'can_manage',return_value=True), \
             patch.object(materials,'item_file_page',return_value={'items':[]}), \
             patch.object(materials,'item_history_page',return_value={'items':[]}), \
             patch.object(materials,'item_sync',return_value={}) as sync:
            materials.detail('fixture',uid='owner')
        self.assertEqual(sync.call_args.args[2],[cached])


if __name__=='__main__':unittest.main()
