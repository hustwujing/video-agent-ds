"""Bounded cleanup for private export attempts that were never published."""
from .error_diagnostics import boundary_error, boundary_detail, report
import json
import logging
import os
from pathlib import Path
import signal
import sys
from threading import Event, Thread
import time

from . import db, material_export_delivery as delivery
from .runtime_config import allocation, value

log=logging.getLogger(__name__)
wake=Event()


def child(folder,parent):
    signal.signal(signal.SIGALRM,lambda *_:os._exit(124))
    signal.alarm(value('LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS'))
    def watch():
        while os.getppid()==parent:time.sleep(.5)
        os._exit(125)
    Thread(target=watch,daemon=True).start()
    job=json.loads((folder/'job.json').read_text())
    try:
        delivery.remove_local(job)
        outcome={'cleaned':True}
    except Exception as error:
        # Never serialize SDK exception text or signed URLs to user records/logs.
        log.warning('Export delivery child failed: %s',type(error).__name__)
        outcome={'error':'export_delivery_failed','boundary':boundary_error(error)}
    (folder/'result.json').write_text(json.dumps(outcome))


def execute(job,stopping):
    from .material_export_worker import observe_stage, workspace
    from .process import run
    next_heartbeat=0.
    def check():
        nonlocal next_heartbeat
        if stopping.is_set():
            raise RuntimeError('Export delivery stopping')
        if time.monotonic()>=next_heartbeat:
            if not delivery.heartbeat(job):
                raise RuntimeError('Export delivery lease lost')
            next_heartbeat=time.monotonic()+5
    phase = 'cleanup'
    evidence = {}
    observed = 'failed'
    observe_stage(job, phase, 'started')
    try:
        check()
        with workspace(reservation=1024**2) as (folder,lease_fd):
            payload={key:job[key] for key in ('id','job_key','lease','local_ref','local_upload_id','local_pending','verified','discard')}
            (folder/'job.json').write_text(json.dumps(payload))
            result=run([sys.executable,'-m','shared.material_export_delivery_worker',str(folder),str(os.getpid())],
                       timeout=value('LIBRARY_EXPORT_UPLOAD_TIMEOUT_SECONDS'),check=check,pass_fds=(lease_fd,),
                       on_stderr=lambda _:None,output_limit=128*1024)
            check()
            if result.returncode:
                evidence = boundary_detail({'returncode':result.returncode})
            path=folder/'result.json'
            if result.returncode or not path.is_file() or path.stat().st_size>16384:
                raise RuntimeError('Export delivery subprocess interrupted')
            outcome=json.loads(path.read_text())
        if outcome.get('cleaned'):
            if delivery.finished(job):
                observed = 'committed'
        else:
            evidence = boundary_detail(outcome.get('boundary'))
            delivery.failed(job,outcome.get('error','export_delivery_failed'))
    except Exception as error:
        evidence = {**boundary_error(error), **evidence}
        log.warning('Export delivery execution failed: %s',type(error).__name__)
        delivery.failed(job,'export_delivery_interrupted')
    finally:
        observe_stage(job, phase, observed, evidence)


def loop(stopping):
    while not stopping.is_set():
        try:
            job=delivery.claim()
            if job:
                execute(job,stopping)
                continue
        except Exception as error:
            report("material.export.scheduler.failed",level=logging.ERROR,phase="delivery",
                   boundary=boundary_error(error))
            log.warning('Export delivery scheduler failed')
        wake.wait(5);wake.clear()


def start(stopping):
    threads=[]
    for _ in range(allocation('CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS','MEDIA_WORKER_COUNT')):
        thread=Thread(target=loop,args=(stopping,),name='export-delivery',daemon=True)
        thread.start();threads.append(thread)
    return threads


if __name__=='__main__':child(Path(sys.argv[1]),int(sys.argv[2]))
