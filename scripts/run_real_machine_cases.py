"""Run cataloged real-machine suites and emit impact-aware case results."""

import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import shlex
import subprocess


ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--manifest',type=Path,default=ROOT/'tests/real_machine_cases.json')
    parser.add_argument('--affected',action='append',default=[]);parser.add_argument('--origin',choices=['existing','new'])
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    manifest=json.loads(args.manifest.read_text());selected=[]
    for case in manifest['cases']:
        if args.origin and case['origin']!=args.origin:continue
        if args.affected and not set(args.affected)&set(case['impacts']):continue
        selected.append(case)
    runnable=[case for case in selected if all(os.getenv(name) for name in case.get('requires_env',[]))
              and all(os.getenv(name)==value for name,value in case.get('requires_env_values',{}).items())]
    commands=[]
    for case in runnable:
        if case['suite_command'] not in commands:commands.append(case['suite_command'])
    results={};environment={**os.environ,'PYTHONPATH':str(ROOT)}
    for command in commands:
        path=ROOT/command
        if path.suffix=='.py':argv=[str(ROOT/'.venv/bin/python'),str(path)]
        elif path.suffix=='.cjs':argv=['node',str(path)]
        elif path.suffix=='.sh':argv=['bash',str(path)]
        else:raise ValueError('Unsupported suite command: '+command)
        run=subprocess.run(argv,cwd=ROOT,env=environment,text=True,capture_output=True)
        results[command]={'passed':run.returncode==0,'returncode':run.returncode,'stdout_tail':run.stdout[-12000:],'stderr_tail':run.stderr[-12000:]}
        if run.returncode:
            break
    case_results=[{**case,'status':'skipped' if case not in runnable else
                   'passed' if results.get(case['suite_command'],{}).get('passed') else
                   'failed' if case['suite_command'] in results else 'not_run'} for case in selected]
    report={'started_at':datetime.now(timezone.utc).isoformat(),'manifest_total':manifest['total_cases'],'selected_cases':len(selected),
            'passed':sum(row['status']=='passed' for row in case_results),'failed':sum(row['status']=='failed' for row in case_results),
            'skipped':sum(row['status']=='skipped' for row in case_results),'not_run':sum(row['status']=='not_run' for row in case_results),
            'affected':args.affected,'suites':results,'cases':case_results}
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:report[key] for key in ('selected_cases','passed','failed','skipped','not_run')},ensure_ascii=False))
    raise SystemExit(1 if report['failed'] or report['not_run'] else 0)


if __name__=='__main__':main()
