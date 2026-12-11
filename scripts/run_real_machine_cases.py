"""Run cataloged real-machine suites and emit impact-aware case results."""

import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time


ROOT=Path(__file__).resolve().parents[1]


def selector_result(selector, suite):
    """Keep per-case truth when one case fails inside a shared unittest suite."""
    if not suite:
        return None
    for line in suite['output'].splitlines():
        try:
            record=json.loads(line)
        except (TypeError,ValueError):
            record=None
        if isinstance(record,dict) and record.get('case')==selector and isinstance(record.get('passed'),bool):
            return record['passed']
        stripped=line.strip()
        if stripped.startswith(selector+' (') and ' ... ' in stripped:
            result=stripped.rsplit(' ... ',1)[-1]
            if result=='ok' or result.startswith('skipped '):
                return True
            if result in {'FAIL','ERROR'}:
                return False
    if not suite.get('passed'):
        failed=('FAIL: '+selector, 'ERROR: '+selector)
        if any(marker in suite['output'] for marker in failed):
            return False
        if selector in suite['output'] and 'Ran ' in suite['output']:
            return True
    return suite.get('passed')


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
    overall_started=datetime.now(timezone.utc);results={};environment={**os.environ,'PYTHONPATH':str(ROOT)}
    for command in commands:
        path=ROOT/command
        if path.suffix=='.py':argv=[sys.executable,str(path)]
        elif path.suffix=='.cjs':argv=['node',str(path)]
        elif path.suffix=='.sh':argv=['bash',str(path)]
        else:raise ValueError('Unsupported suite command: '+command)
        started=datetime.now(timezone.utc);clock=time.monotonic()
        run=subprocess.run(argv,cwd=ROOT,env=environment,text=True,capture_output=True)
        combined=(run.stdout+'\n'+run.stderr)[-1000000:]
        results[command]={'passed':run.returncode==0,'returncode':run.returncode,
                          'started_at':started.isoformat(),'finished_at':datetime.now(timezone.utc).isoformat(),
                          'duration_seconds':round(time.monotonic()-clock,3),'output':combined}
        if run.returncode:
            break
    case_results=[]
    for case in selected:
        suite=results.get(case['suite_command'],{});lines=[]
        outcome=selector_result(case['selector'],suite)
        status=('skipped' if case not in runnable else 'passed' if outcome is True else
                'failed' if outcome is False else 'not_run')
        if suite:
            lines=[line[-2000:] for line in suite['output'].splitlines() if case['selector'] in line][-20:]
        case_results.append({**case,'status':status,'execution':{
            'suite_started_at':suite.get('started_at'),'suite_finished_at':suite.get('finished_at'),
            'suite_duration_seconds':suite.get('duration_seconds'),'selector_evidence':lines,
            'assertion_surfaces':case.get('asserts',[]),
            'note':('等待显式授权，未冒充通过' if status=='skipped' else
                    '同一 suite 内逐测试执行；selector 证据为空时以 suite 的完整输出和退出码为准')}})
    report={'started_at':overall_started.isoformat(),'finished_at':datetime.now(timezone.utc).isoformat(),
            'duration_seconds':round((datetime.now(timezone.utc)-overall_started).total_seconds(),3),
            'code_commit':subprocess.run(['git','rev-parse','HEAD'],cwd=ROOT,text=True,capture_output=True).stdout.strip(),
            'manifest_total':manifest['total_cases'],'selected_cases':len(selected),
            'passed':sum(row['status']=='passed' for row in case_results),'failed':sum(row['status']=='failed' for row in case_results),
            'skipped':sum(row['status']=='skipped' for row in case_results),'not_run':sum(row['status']=='not_run' for row in case_results),
            'affected':args.affected,'suites':results,'cases':case_results}
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:report[key] for key in ('selected_cases','passed','failed','skipped','not_run')},ensure_ascii=False))
    raise SystemExit(1 if report['failed'] or report['not_run'] else 0)


if __name__=='__main__':main()
