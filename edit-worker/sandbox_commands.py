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


STEPS = {
    'network': '网络配置', 'capabilities': '运行环境探测', 'dependencies': '媒体依赖检查',
    'harness': 'Agent 环境检查', 'unpack': 'Agent 安装包解压', 'launch': 'Agent 启动',
}


REJECTIONS = {
    'resource_exhausted': ('沙箱命令被限流或资源额度已满', '稍后核对沙箱配额'),
    'unauthenticated': ('沙箱命令鉴权失败', '请管理员检查沙箱访问凭证'),
    'invalid_argument': ('沙箱服务拒绝了命令参数', '请核对沙箱运行环境及命令配置'),
}


class Commands:
    def __init__(self, sandbox, deadline):
        self.sandbox = sandbox
        self.deadline = deadline

    def run(self, command, *, user, timeout, cwd=None, background=False, step=None):
        import httpx
        from shared import process, telemetry
        from shared.errors import Failure, OperationError
        from shared.runtime_config import value
        from shared.settings import DATA

        label = STEPS[step] if step else ('Agent 启动' if background else '准备')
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
        sdk_error = None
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
            if not isinstance(receipt, dict) or type(receipt.get('ok')) is not bool:
                raise RuntimeError('Invalid sandbox command receipt')
            if not receipt['ok']:
                name = receipt.get('sdk_error')
                if isinstance(name, str) and len(name) <= 64 and name.isascii() and name.isidentifier():
                    sdk_error = name
                kind = receipt.get('kind')
                code = receipt.get('exit_code')
                phase = 'sandbox_launch' if background else 'sandbox_preparation'
                if kind in REJECTIONS:
                    message, guidance = REJECTIONS[kind]
                    message = f'{message}（{label}）'
                elif kind == 'exit' and not background and type(code) is int and 0 < abs(code) <= 2**31:
                    message, guidance = f'沙箱{label}命令执行失败，退出码 {code}', '请检查沙箱环境和依赖'
                else:
                    message = None
                if message:
                    failure = Failure('sandbox_command_' + kind, message, phase, guidance)
                    telemetry.event('sandbox.command.rejected', background=background, command_step=step, error_code=failure.code,
                                    error_phase=phase, exit_code=code if kind == 'exit' else None)
                    raise OperationError(failure)
                if kind == 'timeout':
                    raise httpx.ReadTimeout('Sandbox command timed out')
                if receipt.get('transport'):
                    raise httpx.ReadError('Sandbox command transport failed')
                raise RuntimeError('Sandbox command rejected or failed')
            if not isinstance(receipt.get('stdout'), str):
                raise RuntimeError('Invalid sandbox command output')
            return SimpleNamespace(stdout=receipt['stdout'])
        except OperationError:
            raise
        except Exception as exc:
            reason = ('等待命令回执超时' if isinstance(exc, (subprocess.TimeoutExpired, httpx.TimeoutException))
                      else '命令连接中断' if isinstance(exc, httpx.TransportError) else '未获得有效命令回执')
            telemetry.event('sandbox.command.interrupted', background=background, command_step=step, reason=reason,
                            error_type=type(exc).__name__, sdk_error=sdk_error, timeout_ms=round(seconds * 1000))
            if background:
                # The remote mkdir fence may have fired. Observe the original
                # revision and receipt under the existing remote retry policy.
                raise OperationError(Failure('sandbox_launch_unconfirmed', f'沙箱{reason}，启动结果尚未确认',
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
    from e2b.exceptions import AuthenticationException, InvalidArgumentException, RateLimitException, TimeoutException
    from e2b.sandbox.commands.command_handle import CommandExitException
    from e2b.sandbox_sync.commands.command import Commands as SDKCommands
    from packaging.version import Version
    args = json.loads(raw)
    config = ConnectionConfig(extra_sandbox_headers=args.pop('headers'),
                              request_timeout=args.pop('request_timeout'))
    client = SDKCommands(args.pop('url'), config, Version(args.pop('version')))
    try:
        result = client.run(args.pop('command'), **args)
        reply = dict(ok=True, stdout='' if args['background'] else result.stdout)
    except RateLimitException:
        reply = dict(ok=False, kind='resource_exhausted')
    except AuthenticationException:
        reply = dict(ok=False, kind='unauthenticated')
    except InvalidArgumentException:
        reply = dict(ok=False, kind='invalid_argument')
    except CommandExitException as exc:
        reply = dict(ok=False, kind='exit', exit_code=exc.exit_code)
    except (TimeoutException, httpx.TimeoutException):
        reply = dict(ok=False, kind='timeout')
    except Exception as exc:
        reply = dict(ok=False, transport=isinstance(exc, httpx.TransportError), sdk_error=type(exc).__name__[:64])
    print(json.dumps(reply), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
