"""Trusted offline ASR child. Resource fences are set before importing native libraries."""
import ctypes
import json
import math
import os
from pathlib import Path
import resource
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared.errors import safe_reason
from shared.error_diagnostics import boundary_error


def main():
    request_path, output_path = map(Path, sys.argv[1:])
    if request_path.stat().st_size > 16384:
        raise ValueError('ASR request exceeds 16384 bytes')
    request = json.loads(request_path.read_bytes())
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError('ASR parent fence failed')
    if os.getppid() != request['parent_pid']:
        raise RuntimeError('ASR parent already exited')
    resource.setrlimit(resource.RLIMIT_AS, (request['memory_bytes'], request['memory_bytes']))
    resource.setrlimit(resource.RLIMIT_FSIZE, (request['output_bytes'], request['output_bytes']))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(request['model'], device='cpu', compute_type='int8',
                             cpu_threads=request['cpu_threads'], num_workers=1, local_files_only=True)
        segments, info = model.transcribe(request['path'], language=request['language'], beam_size=5,
            condition_on_previous_text=False, no_speech_threshold=.6, compression_ratio_threshold=2.2,
            # Leading music produced a false first decoding window in the real
            # Chinese fixture. Conservative bundled Silero VAD retains quiet
            # speech and restores original timestamps; no keyword deletion,
            # model retry, runtime download or additional process is involved.
            log_prob_threshold=-1., vad_filter=True,
            vad_parameters={'threshold': .2, 'min_silence_duration_ms': 500, 'speech_pad_ms': 1000})
        if not math.isfinite(info.duration) or not 0 < info.duration <= request['max_duration']:
            raise ValueError(f'Decoded duration={info.duration} limit={request["max_duration"]}')
        result, total_bytes = [], 0
        for segment in segments:
            record = {'start': round(float(segment.start), 2), 'end': round(float(segment.end), 2),
                      'text': segment.text.strip()}
            total_bytes += len(json.dumps(record, ensure_ascii=False).encode())
            if len(result) >= request['segment_limit'] or total_bytes > request['output_bytes'] // 2:
                raise ValueError(f'Segment count={len(result)+1} limit={request["segment_limit"]}; bytes={total_bytes} limit={request["output_bytes"] // 2}')
            if not all(math.isfinite(record[key]) for key in ('start', 'end')):
                raise ValueError('ASR timestamp is not finite')
            result.append(record)
        response = {'ok': True, 'segments': result, 'language': info.language,
                    'text': ' '.join(row['text'] for row in result), 'duration_sec': info.duration,
                    'peak_rss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    except Exception as error:
        # Never emit transcript, input path, credentials or a native traceback.
        response = {'ok': False, 'code': 'asr_process_failed',
                    'message': '本地语音识别失败：' + type(error).__name__,
                    'error_type': type(error).__name__, 'boundary':boundary_error(error), 'reason': safe_reason(str(error)) or type(error).__name__}
    encoded = json.dumps(response, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > request['output_bytes']:
        raise ValueError('ASR encoded result exceeds limit')
    output_path.write_bytes(encoded)


if __name__ == '__main__':
    main()
