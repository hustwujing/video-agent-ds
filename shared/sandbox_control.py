"""Bounded, isolated control-plane reads/cleanup of one original allocation.

No create/execute operation is exposed. The caller enforces a process deadline;
credentials travel through an anonymous file descriptor, never argv or logs.
"""
import json
import re
import sys
from tempfile import TemporaryFile

from . import process
from .error_diagnostics import ResponseProbe, report as diagnostic_event
from .runtime_config import value
from .settings import DATA

MAX_IDS = 16


def control(operation, metadata, known=(), *, options):
    if operation not in {'list', 'retire'}:
        raise ValueError('Unsupported sandbox control operation')
    request = json.dumps({'operation': operation, 'metadata': metadata,
                          'known': list(known), 'options': options}).encode()
    if len(request) > 16384:
        raise ValueError('Sandbox control input exceeds bound')
    probe = ResponseProbe()
    probe.phase = 'control_process'
    result = None
    try:
        with TemporaryFile(dir=DATA / 'tmp') as source:
            source.write(request); source.seek(0)
            result = process.run([sys.executable, '-m', 'shared.sandbox_control'], stdin=source,
                                 timeout=value('EXTERNAL_RECONCILE_REQUEST_SECONDS'),
                                 output_limit=65536, on_stderr=lambda _: None)
        if result.returncode:
            raise RuntimeError('Sandbox control process failed')
        reply = probe.require(probe.decode(result.stdout), dict, 'root')
        probe.require(reply.get('ok'), bool, 'ok')
        return reply
    except Exception as error:
        diagnostic_event('sandbox.control_failed', operation=operation, diagnostic=probe.snapshot(error),
                  exit_code=result.returncode if result else None,
                  stdout_bytes=len(result.stdout or b'') if result else None,
                  stderr_bytes=len(result.stderr or b'') if result else None)
        raise



def execute(request):
    from e2b import Sandbox
    from e2b.exceptions import SandboxNotFoundException
    from e2b.sandbox.sandbox_api import SandboxQuery
    from .errors import safe_reason, exception_site
    operation = request['operation']
    if operation not in {'list', 'retire'}:
        raise ValueError('Unsupported sandbox control operation')
    known = list(dict.fromkeys(request['known']))
    if len(known) > 2 or any(not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',ident) for ident in known):
        raise ValueError('Too many original sandbox identities')
    metadata=request['metadata']
    if (set(metadata)!={'app','job_id','allocation_token'} or metadata['app']!='updream-video-agent-ds'
            or any(not re.fullmatch(r'[0-9a-f]{32}',metadata[key]) for key in ('job_id','allocation_token'))):
        raise ValueError('Invalid original allocation identity')
    opts = {**request['options'], 'request_timeout': 15}
    deleted = []
    try:
        # A broken list endpoint must not prevent deleting known original IDs.
        if operation == 'retire':
            for ident in known:
                try: Sandbox.kill(ident, **opts)
                except SandboxNotFoundException: pass
                deleted.append(ident)
        pager = Sandbox.list(query=SandboxQuery(metadata=request['metadata']), limit=MAX_IDS, **opts)
        items = pager.next_items(**opts) if pager.has_next else []
        if len(items) > MAX_IDS or pager.has_next:
            raise ValueError('Original allocation inventory exceeds bounded page')
        ids = list(dict.fromkeys(item.sandbox_id for item in items))
        if any(not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',ident) for ident in ids):
            raise ValueError('Invalid provider sandbox identity')
        if operation == 'retire':
            for ident in ids:
                if ident in deleted: continue
                try: Sandbox.kill(ident, **opts)
                except SandboxNotFoundException: pass
                deleted.append(ident)
        return {'ok': True, 'ids': ids, 'deleted': deleted}
    except Exception as error:
        return {'ok': False, 'deleted': deleted, 'error_type': type(error).__name__[:120],
                'reason': safe_reason(str(error)), 'frames': exception_site(error)}


def main():
    raw = sys.stdin.buffer.read(16385)
    if len(raw) > 16384: raise ValueError('Sandbox control input exceeds bound')
    print(json.dumps(execute(json.loads(raw)), ensure_ascii=False))


if __name__ == '__main__': main()
