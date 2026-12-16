"""Read one physical Milvus collection under its parent process deadline."""
import ctypes
import json
import os
import resource
import signal
import sys
import sqlite3


def main():
    parent=int(sys.argv[1])
    if ctypes.CDLL(None,use_errno=True).prctl(1,signal.SIGKILL,0,0,0)!=0:
        raise RuntimeError('Cannot arm material audit parent-death guard')
    if os.getppid()!=parent:return
    resource.setrlimit(resource.RLIMIT_AS,(4*1024**3,4*1024**3))
    from . import material_search
    from .errors import safe_reason,exception_site
    from .runtime_config import value
    iterator=None
    projection=sqlite3.connect("file:"+sys.argv[3]+"?mode=ro",uri=True) if len(sys.argv)>3 else None
    try:
        iterator=material_search.client().query_iterator(collection_name=sys.argv[2],
            batch_size=value('LIBRARY_INDEX_AUDIT_BATCH_SIZE'),filter='',output_fields=['doc_hash','doc_key','item_id','item_version'] if projection else ['doc_hash'],
            consistency_level='Strong',timeout=material_search.timeout())
        count=0;checksum=0
        while rows:=iterator.next():
            for row in rows:
                if projection:
                    expected=projection.execute('SELECT item_id,item_version FROM documents WHERE doc_key=?',(row['doc_key'],)).fetchone()
                    if expected!=(row['item_id'],row['item_version']):continue
                checksum^=int(row['doc_hash'][:16],16);count+=1
        reply={'ok':True,'count':count,'checksum':f'{checksum:016x}'}
    except Exception as error:
        reply={'ok':False,'error':{'error_type':type(error).__name__[:120],
                                 'reason':safe_reason(str(error)),'frames':exception_site(error)}}
    finally:
        if iterator is not None:iterator.close()
        if projection is not None:projection.close()
        material_search.reset_client()
    print(json.dumps(reply),flush=True)


if __name__=='__main__':main()
