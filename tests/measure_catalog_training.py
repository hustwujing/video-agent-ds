"""Owned synthetic feature spool: actual child RSS at default and maximum matrix budgets.

This measures training only, not user concurrency or tokenization quality.
"""
import json
import os
from pathlib import Path
import sys
import tempfile

from shared import process
from shared.catalog_training import Spool

ROOT=Path(__file__).resolve().parents[1]


def measure(rows,vocabulary,batch,passes):
    with tempfile.TemporaryDirectory(prefix='catalog-rss-') as folder:
        root=Path(folder);path=root/'training.sqlite';output=root/'encoder.json';metrics=root/'time.txt'
        spool=Spool(path)
        try:
            terms=8192;width=32
            # Exact bounded TF records in the same persisted format produced
            # by Spool.add. No full corpus or dense matrix is built by this probe.
            for index in range(rows):
                tf={f'term{(index*width+offset)%terms:05d}':1. for offset in range(width)}
                spool.connection.execute('INSERT INTO semantic_rows(doc_key,kind,tf) VALUES(?,?,?)',
                    (str(index),'blueprint',json.dumps(tf)))
                spool.connection.executemany('INSERT INTO semantic_terms(kind,token,df) VALUES(?,?,1) '
                    'ON CONFLICT(kind,token) DO UPDATE SET df=df+1',
                    [(kind,term) for term in tf for kind in ('blueprint','all')])
                if index%128==127:spool.commit()
            spool.connection.execute('INSERT INTO semantic_counts(kind,n,length) VALUES(?,?,?)',
                                     ('blueprint',rows,rows*width))
            spool.commit()
        finally:spool.close()
        env={**os.environ,'PYTHONPATH':str(ROOT),'TMPDIR':str(root),'SQLITE_TMPDIR':str(root),
            'OPENBLAS_NUM_THREADS':'1','OMP_NUM_THREADS':'1','MKL_NUM_THREADS':'1',
            'XIAOBAI_LIBRARY_SEMANTIC_VOCAB_LIMIT':str(vocabulary),
            'XIAOBAI_LIBRARY_SEMANTIC_BATCH_SIZE':str(batch),'XIAOBAI_LIBRARY_SEMANTIC_PASSES':str(passes)}
        launcher=('import os,sys;from shared.catalog_training import main;'
                  'sys.argv=[sys.argv[0],str(os.getppid()),*sys.argv[1:]];main()')
        result=process.run(['/usr/bin/time','-f','%M %e','-o',str(metrics),sys.executable,'-c',launcher,
            str(path),str(output)],env=env,cwd=ROOT,timeout=120,on_stderr=lambda _:None,output_limit=65536)
        if result.returncode:raise RuntimeError(result.stderr.decode()[:1000])
        rss,seconds=metrics.read_text().split()
        return {'rows':rows,'vocabulary':vocabulary,'batch':batch,'passes':passes,'rss_kib':int(rss),
                'seconds':float(seconds),'model_bytes':json.loads(result.stdout)['bytes'],'spool_bytes':path.stat().st_size}


if __name__=='__main__':
    for config in ((512,2048,64,3),(512,8192,128,6),(4096,8192,128,6)):
        print(json.dumps(measure(*config)),flush=True)
