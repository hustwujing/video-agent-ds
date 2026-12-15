"""One SDK create under a hard process deadline, after SQL identity admission."""
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryFile

from shared import process, telemetry as obs
from shared.errors import Failure, OperationError
from shared.runtime_config import value
from shared.settings import DATA


def pending():
    return OperationError(Failure('sandbox_allocation_pending', '正在核对沙箱创建结果',
        'sandbox_allocation', '保留原创建身份继续核对，不重复创建', True, 'unknown'))


def create(options, *, deadline):
    seconds = min(float(deadline), value('SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS'))
    if seconds <= 0:
        raise pending()
    request = json.dumps(options).encode()
    if len(request) > 16384:
        raise ValueError('Sandbox creation input exceeds bound')
    try:
        with TemporaryFile(dir=DATA / 'tmp') as source:
            source.write(request); source.seek(0)
            result = process.run([sys.executable, '-m', 'sandbox_create', str(os.getpid())],
                env={**os.environ, 'PYTHONPATH': os.pathsep.join((str(Path(__file__).resolve().parent),
                     str(Path(__file__).resolve().parents[1])))},
                stdin=source, timeout=seconds, output_limit=65536, on_stderr=lambda _: None)
        if result.returncode:
            raise RuntimeError('Sandbox creation process exited without a receipt')
        receipt = json.loads(result.stdout)
        if receipt.get('ok') is not True:
            obs.event('sandbox.create.failed', error_type=receipt.get('error_type'),
                      reason=receipt.get('reason'), frames=receipt.get('frames'),
                      **options.get('metadata', {}))
            raise pending()
        return restore(receipt, options)
    except OperationError:
        raise
    except Exception as error:
        # Never expose captured SDK output, which may contain connection tokens.
        obs.event('sandbox.create.failed', error_type=type(error).__name__,
                  **options.get('metadata', {}))
        raise pending() from error


def restore(receipt, options):
    from e2b import Sandbox
    from e2b.connection_config import ApiParams, ConnectionConfig
    from packaging.version import Version
    ident = receipt['sandbox_id']
    if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', ident):
        raise ValueError('Invalid sandbox receipt identity')
    for key in ('sandbox_domain', 'envd_version', 'envd_access_token', 'traffic_access_token'):
        if receipt[key] is not None and (not isinstance(receipt[key], str) or len(receipt[key]) > 8192):
            raise ValueError('Invalid sandbox connection receipt')
    headers = {'E2b-Sandbox-Id': ident, 'E2b-Sandbox-Port': str(ConnectionConfig.envd_port)}
    if receipt['envd_access_token'] is not None:
        headers['X-Access-Token'] = receipt['envd_access_token']
    config = ConnectionConfig(extra_sandbox_headers=headers,
                              **{k: v for k, v in options.items() if k in ApiParams.__annotations__})
    # The pinned SDK constructor builds local clients only. connect() may resume
    # or extend a remote sandbox, so it must never be used to deserialize create.
    return Sandbox(sandbox_id=ident, sandbox_domain=receipt['sandbox_domain'],
        envd_version=Version(receipt['envd_version']), envd_access_token=receipt['envd_access_token'],
        traffic_access_token=receipt['traffic_access_token'], connection_config=config)


def main():
    # Linux PR_SET_PDEATHSIG closes the socket even if the Worker is SIGKILLed.
    # Checking ppid after arming covers death between exec and prctl.
    import ctypes
    import resource
    import signal
    parent = int(sys.argv[1])
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise RuntimeError('Cannot arm sandbox creation parent-death guard')
    if os.getppid() != parent:
        return
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
    raw = sys.stdin.buffer.read(16385)
    if len(raw) > 16384:
        raise ValueError('Sandbox creation input exceeds bound')
    from e2b import Sandbox
    from shared.errors import safe_reason, exception_site
    try:
        sandbox = Sandbox.create(**json.loads(raw))
        receipt = dict(ok=True, sandbox_id=sandbox.sandbox_id, sandbox_domain=sandbox.sandbox_domain,
            envd_version=str(sandbox._envd_version), envd_access_token=sandbox._envd_access_token,
            traffic_access_token=sandbox.traffic_access_token)
    except Exception as error:
        receipt = dict(ok=False, error_type=type(error).__name__[:120],
                       reason=safe_reason(str(error)), frames=exception_site(error))
    print(json.dumps(receipt), flush=True)


if __name__ == '__main__':
    main()
