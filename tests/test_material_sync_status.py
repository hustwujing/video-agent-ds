from datetime import datetime
import os
import unittest
from unittest.mock import patch

from api.materials import item_sync


class MaterialSyncStatus(unittest.TestCase):
    def test_item_detail_reports_each_process_against_item_revision(self):
        nodes=[
            {'node':'api:1','service':'api','pid':1,'state':'ready','revision':8,'checked_at':datetime(2026,1,1),'error':None},
            {'node':'dsh:2','service':'dsh-worker','pid':2,'state':'ready','revision':7,'checked_at':datetime(2026,1,1),'error':None},
            {'node':'edit:3','service':'edit-worker','pid':3,'state':'error','revision':6,'checked_at':datetime(2026,1,1),'error':'failed'},
        ]
        values={'XIAOBAI_API_INSTANCE_COUNT':'1','XIAOBAI_DSH_WORKER_COUNT':'1',
                'XIAOBAI_EDIT_WORKER_COUNT':'1','XIAOBAI_GENERATION_WORKER_COUNT':'1'}
        with patch.dict(os.environ,values):result=item_sync(7,nodes,details=True)
        self.assertEqual((result['ready'],result['reported'],result['expected'],result['errors']),(2,3,4,1))
        self.assertEqual([row['synced'] for row in result['nodes']],[True,True,False])
        self.assertEqual(result['metadata_state'],'pending')


if __name__=='__main__':unittest.main()
