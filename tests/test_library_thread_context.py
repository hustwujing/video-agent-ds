from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from tools import Tools
from shared import library_paths


class LibraryThreadContext(unittest.TestCase):
    def test_tool_call_rebinds_exact_material_view_in_handler_thread(self):
        with patch.dict('os.environ',{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1'}),tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);workspace=root/'workspace';workspace.mkdir();material=root/'material';material.mkdir()
            tools=Tools({'id':'conversation','lease':'lease'},{'id':'turn'},workspace,store=object(),library_root=material)
            def check(_self,name,args,*,user_script_edit=False):
                self.assertFalse(user_script_edit)
                self.assertEqual(library_paths.current(),material);return {'bound':True}
            with patch.object(Tools,'_call',check):
                with ThreadPoolExecutor(max_workers=1) as pool:self.assertEqual(pool.submit(tools.call,'test',{}).result(),{'bound':True})
            with self.assertRaises(RuntimeError):library_paths.current()


if __name__=='__main__':unittest.main()
