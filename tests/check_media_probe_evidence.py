"""Recheck the 2026-12-22 direct probe observations offline, never submit jobs."""
import argparse
from fractions import Fraction
import hashlib
from itertools import islice
import json
from pathlib import Path
import subprocess


# Evidence only. Neither a production allow list nor a tolerance for future outputs.
FILES = {
    # case: (private fixture name, codec, width, height, seconds requested, frames, SHA-256)
    'G1.1': ('gpt', 'png', 1024, 1024, 0, 0, 'e7b2901051d2b81116032f9f713aed4f11bfd825640172c75619181d8ad9a27e'),
    'G1.2': ('edit', 'png', 1024, 1024, 0, 0, '6dbb74388a120a8adf89167a5a54e814bb402f3200fc8c7be04e74d9dad10ec3'),
    'G1.3': ('gptwide', 'png', 1344, 576, 0, 0, '53b117f0309d8f86a44d2f8e0fb124e07bcb1aae8313e46375bebf1753802f30'),
    'G1.4': ('gpt-floor', 'png', 1024, 640, 0, 0, '3f436f56efe0076707526cebe8d02d202091966253debf869bf6d82920585827'),
    'G1.5': ('gpt-ceil', 'png', 3840, 2160, 0, 0, '6f510f8909d8dedd6dc8e8c4ab20c307e5efc07b597863d2009691789f341e58'),
    'A1-T1': ('ark', 'mjpeg', 2048, 2048, 0, 0, 'f6f0f0ae96f4275c8ef8c8d11ada77932ae5fe26c01a4af9b43514a2c88523a4'),
    'A1-T2': ('arkmin', 'mjpeg', 960, 960, 0, 0, '3212266e49edb06be698e0d81fbc19e9a866de5d0e4a11e994af269d9a02fdf8'),
    'A1-E1': ('arkref', 'mjpeg', 2048, 2048, 0, 0, '2ed4085d57170b3314722dd7b12fe44352dff2f9e4d50ae6be6ae051eb180b66'),
    'A2-T1': ('sed', 'h264', 864, 496, 4, 97, '6a52118fa2fa98efedca6cf121ed5aa69dd43fd08653106756d04fb0385c3b1d'),
    'H1-T1': ('wan', 'h264', 854, 480, 2, 49, '31c7af4563de3d75407aa34e80f49c2da0dd9d90387a0dc3c17e1fd59cfe086e'),
    'PVT1': ('pixverse', 'h264', 854, 480, 3, 73, 'a1a7581e45e2c8e8bf275b9f4ddeff62e5fe04b3835309f6e4b7cb6bca4d99b5'),
}
# The second HTTP 200 in H1-N1 is a failed task query, not a rejected submission.
ERRORS = {
    'G1.6': ('gpt-below', 429, 'RateLimitReached'),
    'G1.7': ('gpt-portrait', 400, 'invalid_value'),
    'A1-N1': ('ark-below', 400, 'InvalidParameter'),
    'A2-N1': ('sed-below', 400, 'InvalidParameter'),
    'H1-N1': ('wan-below', 200, 'InvalidParameter'),
}


def fixture(root, name, limit):
    path = root / name
    if path.resolve() != path or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError('invalid private fixture')
    return path


def verify_file(root, case):
    alias, codec, width, height, seconds, frames, digest = FILES[case]
    path = fixture(root, alias + ('/PVT1.mp4' if case == 'PVT1' else '/artifact'), 50_000_000)
    with path.open('rb') as file:
        if hashlib.file_digest(file, 'sha256').hexdigest() != digest:
            raise ValueError('probe artifact changed')
    streams = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-count_frames',
        '-show_entries', 'stream=codec_name,width,height,avg_frame_rate,nb_read_frames,duration',
        '-of', 'json', str(path),
    ], timeout=20, stderr=subprocess.DEVNULL))['streams']
    stream, = streams  # all three requested silent videos must lack audio tracks
    assert (stream['codec_name'], stream['width'], stream['height']) == (codec, width, height), case
    if seconds:
        assert Fraction(stream['avg_frame_rate']) == 24, case
        assert int(stream['nb_read_frames']) == frames == seconds * 24 + 1, case
        assert abs(Fraction(stream['duration']) - Fraction(frames, 24)) < Fraction(1, 10**6), case


def verify_error(root, case):
    alias, expected_status, code = ERRORS[case]
    events = fixture(root, alias + '/events', 65536).read_text().splitlines()
    records = [json.loads(row) for row in events]
    assert sum(r['event'] == 'submit' for r in records) == 1, case
    assert [r['status'] for r in records if r['event'] == 'http'] == [expected_status], case
    response = json.loads(fixture(root, alias + '/receipt', 65536).read_bytes())
    if case == 'H1-N1':
        assert [r['status'] for r in records if r['event'] == 'query'] == [200], case
        query, = islice((root / alias).glob('query*'), 2)
        result = json.loads(fixture(root, alias + '/' + query.name, 65536).read_bytes())['output']
        assert result['task_id'] and result['task_id'] == response['output']['task_id'], case
        assert result['task_status'] == 'FAILED' and result['code'] == code, case
    else:
        assert response['error']['code'] == code, case


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-root', type=Path, required=True)
    root = parser.parse_args().evidence_root.resolve()
    if not __debug__:
        raise SystemExit('run without -O')
    for cases, check in ((FILES, verify_file), (ERRORS, verify_error)):
        for case in cases:
            try:
                check(root, case)
            except Exception as exc:
                # No payloads, provider IDs, URLs, file names or raw error messages.
                raise SystemExit(f'FAIL {case}: {type(exc).__name__}') from None
    print(f'PASS: {len(FILES)} artifacts, {len(ERRORS)} error cases, no network calls')


if __name__ == '__main__':
    main()
