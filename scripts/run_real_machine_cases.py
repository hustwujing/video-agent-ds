"""Run cataloged real-machine suites and emit impact-aware case results."""

import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import shlex
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import real_machine_acceptance as acceptance
from shared.process import kill_group
from scripts import export_session, ultimate_session


def interleaved_unittest_receipts(suite):
    """Recover only unique verbose unittest completions from an intact successful suite."""
    if (suite.get('returncode') != 0 or suite.get('timed_out') is not False
            or suite.get('output_complete') is not True or not suite.get('passed')):
        return {}
    lines = suite['output'].splitlines()
    pattern = re.compile(r'^(test_\w+) \(([\w.]+)\) \.\.\. (.*)$')
    starts = [(n, m[1], m[3]) for n, line in enumerate(lines) if (m := pattern.fullmatch(line))
              and m[2].endswith('.' + m[1])]
    summaries = [(n, int(m[1])) for n, line in enumerate(lines)
                 if (m := re.fullmatch(r'Ran (\d{1,6}) tests? in [\d.]+s', line))]
    if (not starts or len(starts) != len({name for _,name,_ in starts}) or len(summaries) != 1
            or summaries[0][1] != len(starts) or summaries[0][0] <= starts[-1][0]
            or lines.count('OK') != 1 or lines.index('OK') <= summaries[0][0]):
        return {}
    receipts = {}
    for index, (start, name, inline) in enumerate(starts):
        stop = starts[index+1][0] if index+1 < len(starts) else summaries[0][0]
        segment = [inline, *lines[start+1:stop]]
        if (segment.count('ok') != 1 or any(line.startswith(('FAIL','ERROR','skipped ','expected failure',
                                                           'unexpected success')) for line in segment)):
            return {}
        if inline != 'ok':
            receipts[name] = {'start_line':start+1, 'ok_line':start+segment.index('ok')+1}
    return receipts


def selector_result(selector, suite):
    """Keep per-case truth when one case fails inside a shared unittest suite."""
    if not suite:
        return None
    if 'selector_outcomes' in suite:
        return suite['selector_outcomes'].get(selector)
    outcomes=[]
    for line in suite['output'].splitlines():
        try:
            record=json.loads(line)
        except (TypeError,ValueError):
            record=None
        if isinstance(record,dict) and record.get('case')==selector and isinstance(record.get('passed'),bool):
            outcomes.append(record['passed'])
        stripped=line.strip()
        if stripped.startswith(selector+' (') and ' ... ' in stripped:
            result=stripped.rsplit(' ... ',1)[-1]
            if result.startswith('skipped '):
                outcomes.append(None)
            if result=='ok':
                outcomes.append(True)
            if result in {'FAIL','ERROR'}:
                outcomes.append(False)
        if stripped.startswith(('FAIL: '+selector+' (', 'ERROR: '+selector+' (')):
            outcomes.append(False)
    if False in outcomes:
        return False  # A later success cannot erase an observed failure.
    if outcomes:
        return True if all(value is True for value in outcomes) else None
    if selector in suite.get('interleaved_receipts', {}):
        return True
    if len(suite.get('case_ids', [])) == 1 and suite.get('output_complete', True):
        return suite.get('passed')
    return None  # No explicit evidence this selector ran in a shared suite.


def unit_key(case):
    extra=case.get('suite_args') or []
    return case['suite_command']+(' '+shlex.join(extra) if extra else '')


def command_argv(command,extra):
    path=ROOT/command
    if path.suffix=='.py':return [sys.executable,str(path),*extra]
    if path.suffix=='.cjs':return ['node',str(path),*extra]
    if path.suffix=='.sh':return ['bash',str(path),*extra]
    raise ValueError('Unsupported suite command: '+command)


def capture(argv, environment, *, timeout, output_limit, collector=None, raw_sink=None):
    """Drain bounded output without interrupting paid work merely for noisy logs."""
    if timeout <= 0 or output_limit < 2:
        raise ValueError('Suite timeout and capture budget must be positive')
    head, tail, total = bytearray(), bytearray(), 0
    head_limit = output_limit // 2
    tail_limit = output_limit - head_limit
    deadline = time.monotonic() + timeout
    timed_out = False
    with subprocess.Popen(argv, cwd=ROOT, env=environment, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    for key, _ in selector.select(min(1., remaining)):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        if raw_sink is not None: raw_sink.feed(chunk)
                        if collector is not None: collector.feed('process_output', chunk)
                        total += len(chunk)
                        count = min(max(0, head_limit - len(head)), len(chunk))
                        head.extend(chunk[:count])
                        tail.extend(chunk[count:])
                        if len(tail) > tail_limit:
                            del tail[:-tail_limit]
                if not timed_out:
                    try:
                        proc.wait(timeout=max(.001, deadline - time.monotonic()))
                    except subprocess.TimeoutExpired:
                        timed_out = True
        finally:
            kill_group(proc)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            kill_group(proc, signal.SIGKILL)
            proc.wait(timeout=1)
    if collector is not None: collector.finish_source('process_output', not timed_out)
    if raw_sink is not None: raw_sink.finish(stream_complete=not timed_out)
    truncated = total > output_limit
    marker = b'\n[CAPTURE TRUNCATED: acceptance evidence incomplete]\n' if truncated else b''
    return {'returncode': proc.returncode, 'timed_out': timed_out, 'output_bytes': total,
            'output_complete': not truncated and not timed_out,
            'output': (head + marker + tail).decode(errors='replace')}


def run_unit(key,unit,environment, *, timeout=21600, output_limit=1048576, process_logs=(),
             observation_limit=16384, evidence_root=None):
    from scripts.process_evidence_files import RawEvidence
    started=datetime.now(timezone.utc);clock=time.monotonic();started_clock=time.time()
    collector=acceptance.ProcessCollector(observation_limit=observation_limit)
    collector.add_source('process_output')
    root=Path(evidence_root) if evidence_root is not None else ROOT/'.data/real-machine-evidence'
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    info=root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
        raise ValueError('Evidence root must be an owned private directory')
    directory=Path(tempfile.mkdtemp(prefix='suite-',dir=root))
    session = None
    export_work = None
    if export_session.isolated(unit):
        # Capture only this run's isolated services, even in a mixed live suite.
        export_work, process_logs = export_session.prepare()
        environment = {**environment, export_session.SESSION: export_work.name}
    if unit['command'] == ultimate_session.COMMAND:
        if len(process_logs) + len(ultimate_session.NAMES) > 31:
            raise ValueError('Capacity suite requires six service log slots')
        session, sources = ultimate_session.prepare(environment)
        environment = {**environment, ultimate_session.SESSION: session.name}
        process_logs = [*sources, *process_logs]
    sink=RawEvidence(directory/'process_output.raw.log',output_limit)
    logs=None
    try:
        logs=acceptance.FileLogCapture(process_logs,collector)
        run=capture(command_argv(unit['command'],unit['args']), environment, timeout=timeout,
                    output_limit=output_limit,collector=collector,raw_sink=sink)
    finally:
        try:
            if logs is not None: logs.finish(directory=directory)
        finally: raw_snapshot=sink.finish()
    collector.sources['process_output']['raw_snapshot']=raw_snapshot
    if not raw_snapshot['complete']:
        collector.finish_source('process_output',False)
        collector.missing.add('raw_process_output_incomplete')
        run['output_complete']=False
    if export_work is not None:
        claim = collector.claims.get('live_material_export_all') or {}
        if (not isinstance(claim, dict)
                or acceptance._identities(claim.get('identities', {})).get('execution_id') != export_work.name):
            collector.missing.add('export_session_identity_mismatch')
        if not export_session.completed(export_work):
            collector.missing.add('incomplete_isolated_export_teardown')
    if session is not None:
        claim = collector.claims.get('ultimate_100k_arrival_turnover') or {}
        if (not isinstance(claim, dict)
                or acceptance._identities(claim.get('identities', {})).get('execution_id') != session.name):
            collector.missing.add('capacity_session_identity_mismatch')
    finished_clock=time.time();combined=run['output']
    row={**run, 'passed':run['returncode']==0 and not run['timed_out'], 'started_at':started.isoformat(),
                'finished_at':datetime.now(timezone.utc).isoformat(),'started_epoch':started_clock,'finished_epoch':finished_clock,
                'duration_seconds':round(time.monotonic()-clock,3),'output':combined,
                'execution_class':unit['execution_class'],'case_ids':unit['case_ids'],'argv':command_argv(unit['command'],unit['args']),
                'evidence_directory':str(directory.absolute()),'observation_limit':observation_limit}
    row['collection']={**collector.report(), 'process_exit_code':run['returncode'], 'process_timed_out':run['timed_out'],
        'case_scopes':{case['selector']:acceptance._identities(collector.claims[case['selector']].get('identities',{}))
            for case in unit['cases'] if isinstance(collector.claims.get(case['selector']),dict)}}
    row['interleaved_receipts']=interleaved_unittest_receipts(row)
    row['selector_outcomes']={case['selector']:selector_result(case['selector'],row) for case in unit['cases']}
    row['acceptance']={case['id']:acceptance.evaluate_collected(case,collector.claims.get(case['selector']),
        row['collection'],single_selector=len(unit['cases'])==1) for case in unit['cases']}
    row['output']=acceptance.safe_output(combined)
    if not run['output_complete']:
        for result in row['acceptance'].values():
            if result['status'] != 'failed':
                result['status'] = 'needs_review'
            result['reasons'].append('suite_capture_incomplete')
    row['release_ready']=row['passed'] and run['output_complete'] and len(row['acceptance'])==len(unit['cases']) and all(
        result['status']=='passed' for result in row['acceptance'].values())
    return key,row


def observed_parallel(results):
    events=[]
    for row in results.values():events.extend(((row['started_epoch'],1),(row['finished_epoch'],-1)))
    active=peak=0
    for _,delta in sorted(events,key=lambda item:(item[0],item[1])):
        active+=delta;peak=max(peak,active)
    return peak


def verify_recorded_session(case, claim, log_paths, *, owned_root, execution_id):
    """Independently audit six completed capacity logs; never infer business exit.

    Paths are explicit, in original source order (two API, three executor,
    parent assertions). Existing collection JSON is deliberately not an input.
    Only normalized observations and hashes are returned, never raw log bodies.
    """
    if (not isinstance(execution_id,str) or not acceptance.SAFE_ID.fullmatch(execution_id)
            or '/' in execution_id or execution_id in {'.','..'}):
        raise ValueError('Invalid owned session identity')
    root=Path(owned_root).absolute()
    if root.resolve()!=root or not root.is_dir():raise ValueError('Owned root must be a real directory')
    session=root/execution_id
    if session.resolve()!=session or not session.is_dir():raise ValueError('Owned session directory missing or symlinked')
    paths=[Path(path) if Path(path).is_absolute() else session/path for path in log_paths]
    if len(paths)!=6 or len(set(paths))!=6:raise ValueError('Exactly six distinct source paths required')
    if any(path.parent!=session or path.resolve()!=path for path in paths):
        raise ValueError('Every source must be a direct regular file in the owned session')
    if (any(not re.fullmatch(r'api-[0-9]+\.log',path.name) for path in paths[:2])
            or [path.name for path in paths[2:]]!=['executor-0.log','executor-1.log','executor-2.log','capacity-events.log']):
        raise ValueError('Source order must be original two API, executor 0/1/2, capacity assertions')
    collector=acceptance.ProcessCollector();budget=acceptance.MAX_SCAN_BYTES
    for index,path in enumerate(paths):
        source_id='service_log_'+str(index);fd=None;complete=False
        collector.add_source(source_id,'journal',start_offset=0)
        try:
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):raise OSError('not_regular')
            collector.sources[source_id].update(inode=before.st_ino,device=before.st_dev,
                available_bytes=before.st_size,end_offset=before.st_size)
            remaining=min(before.st_size,budget);budget-=remaining;offset=0
            while remaining:
                chunk=os.pread(fd,min(65536,remaining),offset)
                if not chunk:break
                collector.feed(source_id,chunk);offset+=len(chunk);remaining-=len(chunk)
            after=os.fstat(fd);current=path.lstat()
            fields=lambda value:(value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns,value.st_ctime_ns)
            complete=(offset==before.st_size and fields(before)==fields(after)==fields(current)
                      and stat.S_ISREG(current.st_mode))
            collector.sources[source_id]['captured_end_offset']=offset
        except OSError:
            collector.missing.add('recorded_source_unreadable')
        finally:
            if fd is not None:os.close(fd)
            collector.finish_source(source_id,complete)
            if not complete:collector.missing.add('recorded_source_changed_or_limit')
    if not isinstance(claim,dict) or claim.get('identities',{}).get('execution_id')!=execution_id:
        collector.missing.add('recorded_session_identity_mismatch')
    collection=collector.report()
    gate=acceptance.evaluate_collected(case,claim,collection)
    return {'scope':'independent_recorded_process_audit','business_execution_verified':False,
            'acceptance':gate,'collection':collection}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--manifest',type=Path,default=ROOT/'tests/real_machine_cases.json')
    parser.add_argument('--affected',action='append',default=[]);parser.add_argument('--origin',choices=['existing','new'])
    parser.add_argument('--exclude-exclusive',action='store_true');parser.add_argument('--only-exclusive',action='store_true')
    parser.add_argument('--case-concurrency',type=int,default=1)
    parser.add_argument('--suite-timeout-seconds',type=int,default=21600)
    parser.add_argument('--suite-output-bytes',type=int,default=1048576)
    parser.add_argument('--suite-observation-limit',type=int,default=16384)
    parser.add_argument('--process-log',action='append',type=Path,default=[],
                        help='Explicit service log to capture by inode and appended byte cursor; repeat at most 31 times')
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    if not 1<=args.case_concurrency<=32:raise ValueError('case concurrency must be between 1 and 32')
    if not 1<=args.suite_timeout_seconds<=86400:raise ValueError('suite timeout must be 1..86400 seconds')
    if not 4096<=args.suite_output_bytes<=4194304:raise ValueError('suite capture must be 4096..4194304 bytes')
    if not 64<=args.suite_observation_limit<=16384:raise ValueError('suite observations must be 64..16384')
    if len(args.process_log)>31:raise ValueError('at most 31 additional process logs')
    if args.output.exists():raise ValueError('Refusing to overwrite an existing acceptance report')
    evidence_root=args.output.parent/(args.output.stem+'.evidence')
    if evidence_root.exists():raise ValueError('Refusing to reuse an existing evidence directory')
    limits={'timeout':args.suite_timeout_seconds,'output_limit':args.suite_output_bytes,'process_logs':args.process_log,
            'observation_limit':args.suite_observation_limit,'evidence_root':evidence_root}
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
        unit=units.setdefault(key,{'command':case['suite_command'],'args':case.get('suite_args') or [],'case_ids':[],'cases':[],
                                   'execution_class':case.get('execution_class','parallel')})
        unit['case_ids'].append(case['id'])
        unit['cases'].append(case)
        if case.get('execution_class')=='exclusive':unit['execution_class']='exclusive'
    # Reserve the run before any suite can create external side effects.
    from scripts.process_evidence_files import reserve_run_directory
    capacity = any(unit['command'] == ultimate_session.COMMAND for unit in units.values())
    if capacity and len(args.process_log) + len(ultimate_session.NAMES) > 31:
        raise ValueError('Capacity suite requires six service log slots')
    export_logs = any(export_session.isolated(unit) for unit in units.values())
    reserve_run_directory(evidence_root,len(units),args.suite_output_bytes,bool(args.process_log) or capacity or export_logs)
    overall_started=datetime.now(timezone.utc);results={};environment={**os.environ,'PYTHONPATH':str(ROOT)}
    normal=[item for item in units.items() if item[1]['execution_class']!='exclusive']
    exclusive=[item for item in units.items() if item[1]['execution_class']=='exclusive']
    if args.case_concurrency==1:
        for key,unit in normal+exclusive:
            key,row=run_unit(key,unit,environment,**limits);results[key]=row
            if not row['release_ready']:break
    else:
        with ThreadPoolExecutor(max_workers=args.case_concurrency) as pool:
            futures=[pool.submit(run_unit,key,unit,environment,**limits) for key,unit in normal]
            for future in as_completed(futures):key,row=future.result();results[key]=row
        if all(row['release_ready'] for row in results.values()):
            for key,unit in exclusive:
                key,row=run_unit(key,unit,environment,**limits);results[key]=row
                if not row['release_ready']:break
    case_results=[]
    for case in selected:
        suite=results.get(case_units.get(case['id'],''),{});lines=[]
        outcome=selector_result(case['selector'],suite)
        audit=suite.get('acceptance',{}).get(case['id'],{'status':'needs_review','reasons':['missing_process_and_tool_evidence']})
        skipped=any(line.strip().startswith(case['selector']+' (') and ' ... skipped ' in line
                    for line in suite.get('output','').splitlines())
        status=('failed' if outcome is False or audit['status']=='failed' and audit.get('observed_errors',0)>0 else 'skipped' if case not in runnable or skipped else
                audit['status'] if outcome is True else 'needs_review' if suite and not suite.get('output_complete',True)
                else 'not_run')
        if suite:
            lines=[line[-2000:] for line in suite['output'].splitlines() if case['selector'] in line][-20:]
        case_results.append({**case,'status':status,'business_passed':outcome is True,
            'acceptance':audit if suite else {'status':'not_run','reasons':[]},'execution':{
            'suite_started_at':suite.get('started_at'),'suite_finished_at':suite.get('finished_at'),
            'suite_duration_seconds':suite.get('duration_seconds'),'selector_evidence':lines,
            'execution_class':case.get('execution_class','parallel'),'overlapped':sum(1 for row in results.values() if suite and
                row['started_epoch']<suite.get('finished_epoch',0) and row['finished_epoch']>suite.get('started_epoch',0))>1,
            'assertion_surfaces':case.get('asserts',[]),
            'note':('等待显式授权，未冒充通过' if status=='skipped' else
                    '业务结果与过程验收分别记录；日志或工具路径证据缺失不得算通过')}})
    report={'started_at':overall_started.isoformat(),'finished_at':datetime.now(timezone.utc).isoformat(),
            'duration_seconds':round((datetime.now(timezone.utc)-overall_started).total_seconds(),3),
            'code_commit':subprocess.run(['git','rev-parse','HEAD'],cwd=ROOT,text=True,capture_output=True,timeout=5).stdout.strip(),
            'manifest_total':manifest['total_cases'],'selected_cases':len(selected),
            'passed':sum(row['status']=='passed' for row in case_results),'failed':sum(row['status']=='failed' for row in case_results),
            'skipped':sum(row['status']=='skipped' for row in case_results),'not_run':sum(row['status']=='not_run' for row in case_results),
            'needs_review':sum(row['status']=='needs_review' for row in case_results),
            'affected':args.affected,'execution_mode':'serial' if args.case_concurrency==1 else 'parallel',
            'case_concurrency':args.case_concurrency,'max_observed_parallel_units':observed_parallel(results),
            'suite_timeout_seconds':args.suite_timeout_seconds,'suite_output_bytes':args.suite_output_bytes,
            'suite_observation_limit':args.suite_observation_limit,
            'suites':results,'cases':case_results}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    with os.fdopen(os.open(args.output,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),'w') as target:
        os.fchmod(target.fileno(),0o600)
        target.write(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:report[key] for key in ('selected_cases','passed','failed','skipped','not_run','needs_review')},ensure_ascii=False))
    raise SystemExit(1 if report['failed'] or report['not_run'] or report['needs_review'] else 0)


if __name__=='__main__':main()
