"""One bounded SDK command per occupied edit slot. Never create or resume a sandbox."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryFile
import time
from types import SimpleNamespace

REQUEST_LIMIT = 65536
REPLY_LIMIT = 512 * 1024


class Commands:
    def __init__(self, sandbox, deadline):
        self.sandbox = sandbox
        self.deadline = deadline

    def run(self, command, *, user, timeout, cwd=None, background=False):
        import httpx
        from shared import process, telemetry
        from shared.errors import Failure, OperationError
        from shared.runtime_config import value
        from shared.settings import DATA

        # Remote timeout includes execution for background commands. Only wait
        # locally for their start acknowledgement. Allow foreground commands
        # a short receipt grace period without extending the owning phase.
        request_timeout = value('SANDBOX_PROVIDER_REQUEST_TIMEOUT_SECONDS')
        limit = request_timeout if background else timeout + min(5, request_timeout)
        seconds = min(limit, self.deadline - time.time())
        if seconds <= 0:
            raise httpx.ReadTimeout('Sandbox command phase expired before dispatch')
        request = json.dumps(dict(url=self.sandbox.envd_api_url,
            headers=self.sandbox.connection_config.sandbox_headers,
            version=str(self.sandbox._envd_version), request_timeout=request_timeout,
            command=command, user=user, timeout=timeout, cwd=cwd, background=background)).encode()
        if len(request) > REQUEST_LIMIT:
            raise ValueError('Sandbox command request exceeds bound')
        try:
            with TemporaryFile(dir=DATA / 'tmp') as source:
                source.write(request)
                source.seek(0)
                result = process.run([sys.executable, '-I', str(Path(__file__).resolve()), str(os.getpid())],
                    stdin=source, timeout=seconds, output_limit=REPLY_LIMIT, on_stderr=lambda _: None,
                    env={k: os.environ[k] for k in ('PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR') if k in os.environ})
            if result.returncode:
                raise RuntimeError('Sandbox command child failed')
            receipt = json.loads(result.stdout)
            if not receipt.get('ok'):
                if receipt.get('transport'):
                    raise httpx.ReadError('Sandbox command transport failed')
                raise RuntimeError('Sandbox command rejected or failed')
            return SimpleNamespace(stdout=receipt['stdout'])
        except Exception as exc:
            telemetry.event('sandbox.command.interrupted', background=background,
                            error_type=type(exc).__name__, timeout_ms=round(seconds * 1000))
            if background:
                # The remote mkdir fence may have fired. Observe the original
                # revision and receipt under the existing remote retry policy.
                raise OperationError(Failure('sandbox_launch_unconfirmed', '沙箱启动结果尚未确认',
                    'sandbox_launch', '核对原任务的执行记录，不重复启动', True, 'unknown')) from httpx.ReadError(
                        'Sandbox launch receipt missing')
            if isinstance(exc, subprocess.TimeoutExpired):
                raise httpx.ReadTimeout('Sandbox command receipt deadline expired') from None
            raise


def main():
    import ctypes
    import resource
    import signal
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != int(sys.argv[1]):
        return 1
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
    raw = sys.stdin.buffer.read(REQUEST_LIMIT + 1)
    if len(raw) > REQUEST_LIMIT:
        return 1
    import httpx
    from e2b.connection_config import ConnectionConfig
    from e2b.exceptions import RateLimitException, TimeoutException
    from e2b.sandbox_sync.commands.command import Commands as SDKCommands
    from packaging.version import Version
    args = json.loads(raw)
    config = ConnectionConfig(extra_sandbox_headers=args.pop('headers'),
                              request_timeout=args.pop('request_timeout'))
    client = SDKCommands(args.pop('url'), config, Version(args.pop('version')))
    try:
        result = client.run(args.pop('command'), **args)
        reply = dict(ok=True, stdout='' if args['background'] else result.stdout)
    except Exception as exc:
        reply = dict(ok=False, transport=isinstance(exc, (httpx.TransportError, TimeoutException, RateLimitException)))
    print(json.dumps(reply), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
