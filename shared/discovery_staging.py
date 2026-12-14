"""Prepare bounded discovery inputs in a killable, read-only storage process."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from . import process
from .discovery_contract import MAX_EXCLUSIONS, MAX_IMAGE_BYTES
from .errors import Failure, OperationError
from .runtime_config import value
from .settings import ROOT


INDEX = 'runs/_research/cache/images_index.json'
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024


def remaining(job):
    started = job.get('processing_started_at')
    elapsed = max(0, time.time() - started / 1000) if started is not None else 0
    result = value('DISCOVERY_TIMEOUT_SECONDS') - elapsed
    if result <= 0:
        raise timeout_error()
    return result


def timeout_error():
    return OperationError(Failure('discovery_timeout', '本次素材检索已达到执行期限',
                                 'reference_research', '请查看原任务与已返回结果', False, 'unknown'))


def selected(manifest, args):
    chosen = {}
    if INDEX in manifest:
        chosen[INDEX] = manifest[INDEX]
        if not 0 <= chosen[INDEX]['size'] <= MAX_INDEX_BYTES:
            raise ValueError('检索图片索引超过 4 MiB 上限')
    tokens = args.get('exclude_tokens', [])
    if not isinstance(tokens, list) or len(tokens) > MAX_EXCLUSIONS:
        raise ValueError('排除的检索图片超过数量上限')
    for token in tokens:
        if not re.fullmatch(r'research_img:[0-9a-f]{12}', token):
            continue
        for suffix in ('.png', '.jpg', '.jpeg', '.webp'):
            name = 'runs/_research/cache/char_preview_' + token.split(':')[1] + suffix
            if name in manifest:
                if not 0 <= manifest[name]['size'] <= MAX_IMAGE_BYTES:
                    raise ValueError('检索图片超过 8 MiB 上限')
                chosen[name] = manifest[name]
                break
    return chosen


def stage(job, args, workspace, store, manifest, check=None):
    timeout = remaining(job)
    if check: check()
    chosen = selected(manifest, args)
    if not chosen: return
    document = workspace / '.discovery-stage.json'
    raw = json.dumps(chosen, ensure_ascii=False).encode()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError('检索素材准备清单超过字节上限')
    env = {key: val for key, val in os.environ.items()
           if key in {'PATH','LANG','LC_ALL','TZ','SSL_CERT_FILE','SSL_CERT_DIR','XIAOBAI_DATA'}
           or key.startswith(('XIAOBAI_S3_', 'XIAOBAI_BOS_', 'XIAOBAI_OBJECT_', 'AWS_'))}
    env['PYTHONPATH'] = str(ROOT)
    try:
        with document.open('xb') as output:
            os.chmod(document, 0o600); output.write(raw)
        completed = process.run([sys.executable, '-m', 'shared.discovery_staging', str(document),
                                 str(workspace), str(store.local)], cwd=ROOT, env=env,
                                timeout=min(timeout, remaining(job)), check=check,
                                on_stderr=lambda line: None, output_limit=256 * 1024)
        if completed.returncode:
            # Preserve bounded SDK details privately, without exposing storage URLs.
            from .discovery_diagnostics import _evidence
            error = RuntimeError(completed.stderr.decode(errors='replace')[-8192:])
            evidence = _evidence(error, 'discovery_staging_failed', 'object_storage')
            from . import telemetry
            telemetry.event('discovery.staging_failed', **evidence)
            raise OperationError(Failure('discovery_staging_failed', '检索所需的历史素材未能准备完成',
                                         'workspace_preparing', '请使用排查编号检查素材存储'))
    except subprocess.TimeoutExpired as error:
        raise timeout_error() from error
    finally:
        document.unlink(missing_ok=True)


def main():
    from .objects import ObjectStore
    document, workspace, local = map(Path, sys.argv[1:])
    with document.open('rb') as source:
        raw = source.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES: raise ValueError('Discovery manifest exceeds byte bound')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or len(manifest) > MAX_EXCLUSIONS + 1:
        raise ValueError('Discovery manifest exceeds item bound')
    store = ObjectStore(); store.local = local
    store.hydrate(manifest, workspace, portable=True)


if __name__ == '__main__': main()
