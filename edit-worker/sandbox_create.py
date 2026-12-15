"""One SDK create under a hard process deadline, after SQL identity admission."""
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryFile

from shared import process, telemetry as obs
from shared.errors import Failure, OperationError, SANDBOX_CREATION
from shared.runtime_config import value
from shared.settings import DATA


def pending():
    return OperationError(Failure('sandbox_allocation_pending', '正在核对沙箱创建结果',
        'sandbox_allocation', '保留原创建身份继续核对，不重复创建', True, 'unknown'))


class CreationRejected(OperationError):
    def __init__(self, status):
        super().__init__(SANDBOX_CREATION[status])
        self.http_status = status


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
                      http_status=receipt.get('http_status'), outcome=receipt.get('outcome', 'unknown'),
                      **options.get('metadata', {}))
            if receipt.get('outcome') == 'rejected' and receipt.get('http_status') in SANDBOX_CREATION:
                raise CreationRejected(receipt['http_status'])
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


def create_once(options):
    """Capture only the pinned SDK's create operation, inside its isolated child.

    Sandbox.create can fail after successful allocation (initialization/cleanup).
    Exception class alone therefore cannot prove that creation was rejected.
    The adapter is restored before returning and never changes the host SDK.
    """
    from e2b import Sandbox
    from e2b.api.client.api.sandboxes import post_sandboxes
    from shared.errors import safe_reason, exception_site
    original = post_sandboxes.sync_detailed
    observed = {}; calls = 0

    def capture(**kwargs):
        nonlocal calls
        calls += 1
        if calls != 1:
            raise RuntimeError('Sandbox create cannot be submitted twice')
        response = original(**kwargs)
        observed['http_status'] = int(response.status_code)
        # Even contradictory error replies carrying a resource identity must
        # remain unknown. Never inspect arbitrary reason text for classification.
        observed['has_resource'] = bool(getattr(response.parsed, 'sandbox_id', None))
        if len(response.content) <= 65536:
            try:
                body = json.loads(response.content)
                if isinstance(body, dict):
                    observed['has_resource'] |= bool(body.get('sandboxID') or body.get('sandbox_id'))
            except (ValueError, RecursionError):
                pass
        else:
            observed['has_resource'] = True
        return response

    post_sandboxes.sync_detailed = capture
    try:
        sandbox = Sandbox.create(**options)
        return dict(ok=True, sandbox_id=sandbox.sandbox_id, sandbox_domain=sandbox.sandbox_domain,
            envd_version=str(sandbox._envd_version), envd_access_token=sandbox._envd_access_token,
            traffic_access_token=sandbox.traffic_access_token)
    except Exception as error:
        status = observed.get('http_status')
        rejected = calls == 1 and status in SANDBOX_CREATION and not observed.get('has_resource')
        return dict(ok=False, error_type=type(error).__name__[:120],
                    reason=safe_reason(str(error)), frames=exception_site(error),
                    http_status=status, outcome='rejected' if rejected else 'unknown')
    finally:
        post_sandboxes.sync_detailed = original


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
    receipt = create_once(json.loads(raw))
    print(json.dumps(receipt), flush=True)


if __name__ == '__main__':
    main()
