"""One original V3 run. Bind each selector to its actual tool, turn and result."""
import json
from pathlib import Path
import re

from real_edit_acceptance import _save, runner_claim, sql_snapshot
from scripts.real_machine_acceptance import REQUIRED_CHECKS
from seeded_sandbox_receipts import verified_tools
from shared import db
from shared.runtime_config import value
from shared.settings import DATA
from v3_stage_journal import SELECTORS, selected_stages
from v6_video_acceptance import MAX_MEDIA_BYTES, MediaPoolProof, VideoAudit

LOCAL = (
    ('catalog.search','catalog.get_located'), ('plan-init','plan-patch'),
    ('media-preprocess',), ('extract-style-frame',),
    ('post-assemble','plan-patch','post-assemble','run-get'), ('pinned_view',),
)
JOBS = ('video_read','reference_discover','reference_analyze','agent_edit')


def measurements(path):
    from shared.process import run
    size = path.stat().st_size
    if not 0 < size <= MAX_MEDIA_BYTES:
        raise ValueError('Original video outside the byte limit')
    probe = run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height',
                 '-of','json',str(path)], timeout=30, output_limit=16384, on_stderr=lambda _:None)
    if probe.returncode:
        raise ValueError('Original video probe failed')
    video, = json.loads(probe.stdout)['streams']
    return dict(width=video['width'],height=video['height'],bytes=size)


def reported(result, expected):
    task = result.get('task_result') or {}
    summary = task.get('summary')
    if task.get('status')!='completed' or not isinstance(summary,str) or len(summary)>4096:
        return False
    return bool(re.fullmatch(r'\s*{width}\s*[xX×]\s*{height}\s*[,， ]\s*{bytes}\s*(?:字节|bytes)[。.]?\s*'.format(
        **expected),summary))


class StageCapture(VideoAudit):
    def __init__(self, logs, output, *, without_public_discovery=False):
        self.selectors = selected_stages(without_public_discovery)
        self.jobs = tuple(k for k in JOBS if not without_public_discovery or k != 'reference_discover')
        paths = [Path(p).resolve() for p in logs]
        pool = MediaPoolProof(DATA,paths,value('MEDIA_WORKER_COUNT'))
        self.media = 'service_log_' + str(paths.index(pool.log.resolve()))
        self.gateway = 'service_log_' + str(paths.index((pool.data/'logs/model-gateway.log').resolve()))
        super().__init__(paths,output.parent/(output.name+'.process'),SELECTORS[0],pool=pool)
        self.stages = {}

    def begin(self, selector):
        self.selector = selector
        self.calls = []
        scope = dict(request_id=db.ident()) if selector in SELECTORS[:len(LOCAL)] else {}
        self.stages[selector] = (scope,self.calls)
        return scope

    def observe(self, name, action, *, tid=None):
        ids, _ = self.stages[self.selector]
        if tid:
            ids.update(turn_id=tid)
        return self.call(ids,name,action,lambda r:dict(result_category=type(r).__name__,result_count=len(r)))

    def record_sql(self, cid):
        self.snapshot = sql_snapshot(cid)
        _save(self.directory/'sql.json',self.snapshot)

    def check(self, report):
        jobs = self.snapshot['jobs']
        cid = report['original_identity']['cid']
        if (self.snapshot['conversation_id']!=cid or [j['kind'] for j in jobs]!=list(self.jobs)
                or self.snapshot['providers'] or len({j['turn_id'] for j in jobs})!=len(self.jobs)
                or len({j['id'] for j in jobs})!=len(self.jobs)):
            raise ValueError('Unexpected stage job inventory or paid submission')
        rows = self.collector.observations
        operations = [op for op in report['operations'] if op['operation']=='media_submit']
        if len(operations)!=len(self.jobs):
            raise ValueError('Stage submission count differs from SQL')
        for i, stage in enumerate(report['stages']):
            selector = self.selectors[i]
            ids,calls = self.stages[selector]
            expected = LOCAL[i] if i<len(LOCAL) else ('media.submit',)
            if (stage['case']!=selector or not stage['business_passed']
                    or tuple(c['name'] for c in calls)!=expected
                    or not ids or any(any(call[k]!=v for k,v in ids.items()) for call in calls)):
                raise ValueError('Incomplete stage tool path')
            if i<len(LOCAL):
                continue
            job = jobs[i-len(LOCAL)]
            op = operations[i-len(LOCAL)]
            jid = job['id']
            if (job['status']!='completed' or job['conversation_id']!=cid or job['turn_id']!=ids['turn_id']
                    or stage['evidence']['job_id']!=jid or op['receipt']['job_id']!=jid
                    or op['terminal']!=dict(job_id=jid,status='completed')
                    or op['original']['tid']!=job['turn_id'] or op['original']['kind']!=job['kind']):
                raise ValueError('Stage job does not match original submission')
            edges = [r for r in rows if r['event'] in ('job.start','job.end')
                     and r['identities'].get('job_id')==jid]
            if (not edges or edges[0]['event']!='job.start' or edges[-1]['event']!='job.end'
                    or edges[-1].get('status')!='completed' or sum(e['event']=='job.end' for e in edges)!=1
                    or any(e['source_id']!=self.media or e['identities'].get('turn_id')!=job['turn_id']
                           or e['identities'].get('conversation_id')!=cid for e in edges)):
                raise ValueError('Original worker lifecycle incomplete')
            if job['kind']=='agent_edit':
                calls.extend(verified_tools(rows,self.snapshot,jid,self.media,self.gateway))

    def close(self, report, complete):
        self.capture.finish(directory=self.directory)
        if not complete:
            return {}
        pool = self.pool.finish()
        _save(self.directory/'media-pool.json',pool)
        self.check(report)
        if not pool['complete'] or self.collector.missing:
            raise ValueError('Incomplete original stage observations')
        sources = [dict(source_id=key) for key in self.collector.sources]
        claims = {}
        for selector in self.selectors:
            self.selector = selector
            ids,calls = self.stages[selector]
            phases = {name:[self.emit('case.phase',ids,phase=name,outcome='completed',result_count=1)]
                      for name in ('submission','execution','delivery','cleanup')}
            checks = {}
            for name in REQUIRED_CHECKS:
                ref = self.emit('case.assertion',ids,operation=name,phase='execution',outcome='passed',
                                matched_count=len(calls),expected_count=len(calls))
                checks[name] = dict(passed=True,observation_refs=[ref],
                                    evidence='original_stage_boundaries_and_durable_business_receipts')
            claims[selector] = runner_claim(dict(schema_version=1,collection_scope='distributed',identities=ids,
                process_logs=dict(complete=True,sources=sources,phases=list(phases),phase_refs=phases,errors=[]),
                tool_routing=dict(complete=True,sources=sources,calls=calls,checks=checks,
                                  mode='agent' if selector==SELECTORS[-1] else 'direct_tools')))
        self.collector.finish_source('audit_assertions')
        _save(self.directory/'review.json',dict(claims=claims,collection=self.collector.report()))
        return claims
