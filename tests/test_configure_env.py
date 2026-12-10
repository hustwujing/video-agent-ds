"""The common service loader must export the configured database name."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT=Path(__file__).resolve().parents[1]


class ConfigureEnvironment(unittest.TestCase):
    def test_mysql_database_is_exported_in_a_clean_service_environment(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            data=Path(folder);(data/'mysql.env').write_text('MYSQL_DATABASE=case_database\nMYSQL_USER=case_user\nMYSQL_PASSWORD=case_password\n')
            script='service=api; source shared/configure.sh; python3 -c "import os; print(os.environ.get(\'XIAOBAI_DB_NAME\'))"'
            environment={'PATH':os.environ['PATH'],'XIAOBAI_DATA':str(data),'XIAOBAI_STORAGE_REQUIRE_DATA_DISK':'0'}
            result=subprocess.run(['bash','--noprofile','--norc','-c',script],cwd=ROOT,env=environment,text=True,capture_output=True,check=True)
            self.assertEqual(result.stdout.strip(),'case_database')


if __name__=='__main__':unittest.main()
