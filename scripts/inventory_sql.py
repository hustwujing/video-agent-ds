"""Inventory SQL call sites and DDL with exact adjacent function source hashes."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import subprocess


def inventory(root):
    records=[];contexts={}
    paths=subprocess.check_output(['git','ls-files','--cached','--others','--exclude-standard'],cwd=root,text=True).splitlines()
    for name in sorted(set(paths)):
        path=root/name
        if not path.is_file() or name.startswith(('tests/','deploy/db-audit/')) or path.suffix not in {'.py','.sql'}:continue
        source=path.read_text();digest=hashlib.sha256(source.encode()).hexdigest()
        if path.suffix=='.sql':
            offset=0
            for statement in source.split(';'):
                if statement.strip():records.append({'file':name,'line':source[:offset].count('\n')+1,'function':'DDL','call':'schema','query_expression':statement.strip(),'parameters_expression':None,'file_sha256':digest})
                offset+=len(statement)+1
            continue
        tree=ast.parse(source);parents={child:node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not (isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and node.func.attr in {'execute','executemany','executescript'}):continue
            query_node=node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg in {'query','sql','operation','sql_script'}),None)
            # Redis pipeline.execute() has no SQL argument. Do not call it SQL.
            if query_node is None:continue
            scopes=[];ancestor=node;function=None
            while ancestor in parents:
                ancestor=parents[ancestor]
                if isinstance(ancestor,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                    scopes.append(ancestor.name)
                    if function is None and not isinstance(ancestor,ast.ClassDef):function=ancestor
            full='.'.join(reversed(scopes));key=name+':'+full
            query=ast.get_source_segment(source,query_node)
            records.append({'file':name,'line':node.lineno,'function':full,'call':node.func.attr,'query_expression':query,
                            'parameters_expression':ast.get_source_segment(source,node.args[1]) if len(node.args)>1 else None,'file_sha256':digest})
            contexts[key]={'file':name,'function':full,'line':function.lineno if function else 1,'source':ast.get_source_segment(source,function) if function else source,'file_sha256':digest}
    records.sort(key=lambda row:(row['file'],row['line']))
    occurrences={}
    for number,row in enumerate(records,1):
        signature=row['file']+'|'+row['function']+'|'+str(row['query_expression']);nth=occurrences.get(signature,0);occurrences[signature]=nth+1
        row['key']=hashlib.sha256((signature+'|'+str(nth)).encode()).hexdigest()[:20]
        row['id']=f'SQL-{number:04d}';row['review_status']='pending'
    return records,contexts


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',required=True);args=parser.parse_args()
    root=Path(__file__).resolve().parents[1];output=Path(args.output);output.mkdir(parents=True,exist_ok=True)
    records,contexts=inventory(root)
    (output/'inventory.json').write_text(json.dumps(records,ensure_ascii=False,indent=2)+'\n')
    (output/'contexts.json').write_text(json.dumps(contexts,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'statements':len(records),'files':len({r['file'] for r in records}),'functions':len(contexts),'ddl':sum(r['call']=='schema' for r in records)}))
