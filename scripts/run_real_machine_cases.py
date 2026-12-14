"""Run cataloged real-machine suites and emit impact-aware case results."""

import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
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
    if not suite.get('passed') and len(suite.get('case_ids',[]))>1:
        return None  # No evidence this selector ran before the suite stopped.
    return suite.get('passed')


def unit_key(case):
    extra=case.get('suite_args') or []
    return case['suite_command']+(' '+shlex.join(extra) if extra else '')


def command_argv(command,extra):
    path=ROOT/command
    if path.suffix=='.py':return [sys.executable,str(path),*extra]
    if path.suffix=='.cjs':return ['node',str(path),*extra]
    if path.suffix=='.sh':return ['bash',str(path),*extra]
    raise ValueError('Unsupported suite command: '+command)


def run_unit(key,unit,environment):
    started=datetime.now(timezone.utc);clock=time.monotonic();started_clock=time.time()
    run=subprocess.run(command_argv(unit['command'],unit['args']),cwd=ROOT,env=environment,text=True,capture_output=True)
    finished_clock=time.time();combined=(run.stdout+'\n'+run.stderr)[-1000000:]
    return key,{'passed':run.returncode==0,'returncode':run.returncode,'started_at':started.isoformat(),
                'finished_at':datetime.now(timezone.utc).isoformat(),'started_epoch':started_clock,'finished_epoch':finished_clock,
                'duration_seconds':round(time.monotonic()-clock,3),'output':combined,
                'execution_class':unit['execution_class'],'case_ids':unit['case_ids'],'argv':command_argv(unit['command'],unit['args'])}


def observed_parallel(results):
    events=[]
    for row in results.values():events.extend(((row['started_epoch'],1),(row['finished_epoch'],-1)))
    active=peak=0
    for _,delta in sorted(events,key=lambda item:(item[0],item[1])):
        active+=delta;peak=max(peak,active)
    return peak


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--manifest',type=Path,default=ROOT/'tests/real_machine_cases.json')
    parser.add_argument('--affected',action='append',default=[]);parser.add_argument('--origin',choices=['existing','new'])
    parser.add_argument('--exclude-exclusive',action='store_true');parser.add_argument('--only-exclusive',action='store_true')
    parser.add_argument('--case-concurrency',type=int,default=1)
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    if not 1<=args.case_concurrency<=32:raise ValueError('case concurrency must be between 1 and 32')
    if args.exclude_exclusive and args.only_exclusive:raise ValueError('exclusive filters are mutually exclusive')
    manifest=json.loads(args.manifest.read_text());selected=[]
    for case in manifest['cases']:
        if args.origin and case['origin']!=args.origin:continue
        if args.affected and not set(args.affected)&set(case['impacts']):continue
        exclusive=case.get('execution_class')=='exclusive'
        if args.exclude_exclusive and exclusive:continue
        if args.only_exclusive and not exclusive:continue
        selected.append(case)
    runnable=[case for case in selected if all(os.getenv(name) for name in case.get('requires_env',[]))
              and all(os.getenv(name)==value for name,value in case.get('requires_env_values',{}).items())]
    units={};case_units={}
    for case in runnable:
        key=unit_key(case);case_units[case['id']]=key
        unit=units.setdefault(key,{'command':case['suite_command'],'args':case.get('suite_args') or [],'case_ids':[],
                                   'execution_class':case.get('execution_class','parallel')})
        unit['case_ids'].append(case['id'])
        if case.get('execution_class')=='exclusive':unit['execution_class']='exclusive'
    overall_started=datetime.now(timezone.utc);results={};environment={**os.environ,'PYTHONPATH':str(ROOT)}
    normal=[item for item in units.items() if item[1]['execution_class']!='exclusive']
    exclusive=[item for item in units.items() if item[1]['execution_class']=='exclusive']
    if args.case_concurrency==1:
        for key,unit in normal+exclusive:
            key,row=run_unit(key,unit,environment);results[key]=row
            if not row['passed']:break
    else:
        with ThreadPoolExecutor(max_workers=args.case_concurrency) as pool:
            futures=[pool.submit(run_unit,key,unit,environment) for key,unit in normal]
            for future in as_completed(futures):key,row=future.result();results[key]=row
        if all(row['passed'] for row in results.values()):
            for key,unit in exclusive:
                key,row=run_unit(key,unit,environment);results[key]=row
                if not row['passed']:break
    case_results=[]
    for case in selected:
        suite=results.get(case_units.get(case['id'],''),{});lines=[]
        outcome=selector_result(case['selector'],suite)
        status=('skipped' if case not in runnable else 'passed' if outcome is True else
                'failed' if outcome is False else 'not_run')
        if suite:
            lines=[line[-2000:] for line in suite['output'].splitlines() if case['selector'] in line][-20:]
        case_results.append({**case,'status':status,'execution':{
            'suite_started_at':suite.get('started_at'),'suite_finished_at':suite.get('finished_at'),
            'suite_duration_seconds':suite.get('duration_seconds'),'selector_evidence':lines,
            'execution_class':case.get('execution_class','parallel'),'overlapped':sum(1 for row in results.values() if suite and
                row['started_epoch']<suite.get('finished_epoch',0) and row['finished_epoch']>suite.get('started_epoch',0))>1,
            'assertion_surfaces':case.get('asserts',[]),
            'note':('等待显式授权，未冒充通过' if status=='skipped' else
                    '同一 suite 内逐测试执行；selector 证据为空时以 suite 的完整输出和退出码为准')}})
    report={'started_at':overall_started.isoformat(),'finished_at':datetime.now(timezone.utc).isoformat(),
            'duration_seconds':round((datetime.now(timezone.utc)-overall_started).total_seconds(),3),
            'code_commit':subprocess.run(['git','rev-parse','HEAD'],cwd=ROOT,text=True,capture_output=True).stdout.strip(),
            'manifest_total':manifest['total_cases'],'selected_cases':len(selected),
            'passed':sum(row['status']=='passed' for row in case_results),'failed':sum(row['status']=='failed' for row in case_results),
            'skipped':sum(row['status']=='skipped' for row in case_results),'not_run':sum(row['status']=='not_run' for row in case_results),
            'affected':args.affected,'execution_mode':'serial' if args.case_concurrency==1 else 'parallel',
            'case_concurrency':args.case_concurrency,'max_observed_parallel_units':observed_parallel(results),
            'suites':results,'cases':case_results}
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:report[key] for key in ('selected_cases','passed','failed','skipped','not_run')},ensure_ascii=False))
    raise SystemExit(1 if report['failed'] or report['not_run'] else 0)


if __name__=='__main__':main()
