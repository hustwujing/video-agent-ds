"""Offline speech recognition within the original media task and bounded process."""
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import monotonic

from . import process, telemetry as obs
from .error_diagnostics import boundary_detail, boundary_error
from .errors import Cancelled, OperationError, Failure, safe_reason
from .runtime_config import value
from .settings import DATA

ENGINE = 'faster-whisper/large-v3-turbo'


def locations():
    return DATA / 'bin/asr/bin/python', DATA / 'models/asr-whisper-large-v3-turbo'


def validate_result(result, maximum):
    if not isinstance(result, dict) or type(result.get('ok')) is not bool:
        raise ValueError('ASR response must declare boolean ok')
    if not result['ok']:
        return
    duration = result.get('duration_sec')
    if (type(duration) not in (int, float) or not math.isfinite(duration)
            or not 0 < duration <= maximum):
        raise ValueError(f'ASR decoded duration must be finite within {maximum} seconds')
    segments = result.get('segments')
    if not isinstance(segments, list) or len(segments) > value('ASR_SEGMENT_LIMIT'):
        raise ValueError(f'ASR segments exceed limit={value("ASR_SEGMENT_LIMIT")}')
    if not isinstance(result.get('text'), str) or not isinstance(result.get('language'), str):
        raise ValueError('ASR text and language must be strings')
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get('text'), str):
            raise ValueError('ASR segment structure is invalid')
        if any(type(segment.get(key)) not in (int, float) or not math.isfinite(segment[key])
               for key in ('start', 'end')):
            raise ValueError('ASR timestamps must be finite numbers')


def transcribe(path, *, language=None, duration=None, timeout=None, check=None):
    """Zero SQL and network; check is an optional local cancellation callback."""
    started = monotonic()
    limit = value('ASR_MAX_DURATION_SECONDS')
    deadline = value('ASR_TIMEOUT_SECONDS')
    identity = {'job_id': os.getenv('XIAOBAI_MEDIA_JOB_ID'), 'phase': 'speech_transcription'}
    reason = None
    evidence = {}
    try:
        if check:
            check()
        if timeout is not None:
            requested = float(timeout)
            if not math.isfinite(requested) or requested <= 0:
                raise ValueError('ASR timeout must be positive and finite')
            deadline = min(requested, deadline)
        if duration is None or not math.isfinite(float(duration)) or not 0 < float(duration) <= limit:
            raise OperationError(Failure('asr_duration_limit', '语音转写时长缺失或超出本次上限',
                'speech_transcription', '提供时长在限制内的原片', False, 'none'))
        if language is not None and (not isinstance(language, str) or not re.fullmatch('[a-z]{2,3}', language)):
            raise ValueError('ASR explicit language must be a language code')
        source = Path(path).resolve(strict=True)
        if not source.is_file() or source.stat().st_size == 0:
            raise ValueError('ASR input must be a nonempty local regular file')
        interpreter, model = locations()
        if not interpreter.is_file() or not all((model / name).is_file() for name in
                ('model.bin', 'config.json', 'tokenizer.json', 'preprocessor_config.json', 'vocabulary.json')):
            raise OperationError(Failure('asr_unavailable', '本地语音识别运行环境或模型尚未就绪',
                'speech_transcription', '保留原片，待语音识别恢复后重新分析', False, 'none'))
        temp_root = Path(os.environ.get('TMPDIR') or DATA / 'tmp')
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='local-asr-', dir=temp_root) as directory:
            root = Path(directory)
            request, output = root / 'request.json', root / 'response.json'
            request.write_text(json.dumps({'path': str(source), 'model': str(model),
                'language': language, 'parent_pid': os.getpid(), 'max_duration': limit,
                'memory_bytes': value('ASR_MEMORY_BYTES'), 'cpu_threads': value('ASR_CPU_THREADS'),
                'output_bytes': value('ASR_OUTPUT_BYTES'), 'segment_limit': value('ASR_SEGMENT_LIMIT')}))
            env = {**os.environ, 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
                   'HF_HUB_DISABLE_TELEMETRY': '1', 'OMP_NUM_THREADS': str(value('ASR_CPU_THREADS')),
                   'OPENBLAS_NUM_THREADS': '1', 'MALLOC_ARENA_MAX': '2', 'TOKENIZERS_PARALLELISM': 'false'}
            run = process.run([str(interpreter), str(Path(__file__).with_name('local_asr_process.py')),
                               str(request), str(output)], timeout=deadline, check=check, env=env,
                              on_stderr=lambda line: None, output_limit=value('ASR_OUTPUT_BYTES'))
            if run.returncode != 0 or not output.is_file():
                evidence = boundary_detail({'returncode':run.returncode})
                reason = f'child_returncode={run.returncode}; response_present={output.is_file()}'
                raise OperationError(Failure('asr_process_failed', '本地语音识别进程未返回完整结果',
                    'speech_transcription', '原片已保留，请查看排查记录', False, 'none'))
            actual = output.stat().st_size
            if not 0 < actual <= value('ASR_OUTPUT_BYTES'):
                raise ValueError(f'ASR response bytes={actual} limit={value("ASR_OUTPUT_BYTES")}')
            result = json.loads(output.read_bytes())
            validate_result(result, limit)
            if not result['ok']:
                evidence = boundary_detail(result.get("boundary"))
                reason = safe_reason(str(result.get('reason') or result.get('error_type') or 'child reported failure'))
                raise OperationError(Failure('asr_process_failed', '本地语音识别失败', 'speech_transcription',
                    '原片已保留，请查看排查记录', False, 'none'))
        obs.event('asr.completed', **identity, elapsed_ms=round((monotonic()-started)*1000),
                  duration_sec=duration, segment_count=len(result['segments']), output_bytes=actual)
        return {**result, 'engine': ENGINE, 'elapsed_sec': round(monotonic()-started, 2)}
    except Cancelled:
        raise
    except Exception as error:
        from .db import LeaseLost
        if isinstance(error, LeaseLost):
            raise
        failure = error.failure if isinstance(error, OperationError) else Failure(
            'asr_timeout' if isinstance(error, subprocess.TimeoutExpired) else 'asr_process_failed',
            '本地语音识别超时' if isinstance(error, subprocess.TimeoutExpired) else '本地语音识别未完成',
            'speech_transcription', '原片已保留，请查看排查记录', False, 'none')
        obs.event('asr.failed', level=logging.ERROR, **identity, error_code=failure.code,
                  error_phase=failure.phase, boundary=evidence or boundary_error(error),
                  reason=reason or safe_reason(str(error)), duration_sec=str(duration)[:32], max_duration_sec=limit,
                  elapsed_ms=round((monotonic()-started)*1000), timeout_seconds=deadline,
                  memory_bytes=value('ASR_MEMORY_BYTES'), cpu_threads=value('ASR_CPU_THREADS'),
                  output_limit=value('ASR_OUTPUT_BYTES'), segment_limit=value('ASR_SEGMENT_LIMIT'))
        return {'ok': False, 'engine': ENGINE, 'text': '', 'segments': [],
                'error': failure.public(), 'elapsed_sec': round(monotonic()-started, 2)}
