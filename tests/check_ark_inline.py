"""Replay two private Ark receipts without network, deployment credentials or SQL."""
import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
from time import monotonic
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]

from shared import direct_outputs
from shared.direct_local import run_local
from shared.direct_media import MediaIntent
from shared.direct_media_http import Response
from shared.settings import DATA
from test_direct_media_adapters import adapter


# Observed fixture identity only. Never use these values as production limits.
CASES = {
    'iainline': (True, 13, '55e6b5d02dbec67a59591e83c645c346dfa11403e89c11a90e5e3690d0061ee3'),
    'iinline': (False, 16, '82d0d94425300f006179d349b894cfb97dd4feaa27ab3622e581f73138d604ae'),
}
TASKS = '/contents/generations/tasks'


def check(ok):
    if not ok:
        raise ValueError('invalid offline Ark evidence')


def read(root, name, limit=65536):
    fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
              and not info.st_mode & 0o077 and 0 < info.st_size <= limit)
        value = stream.read(limit + 1)
        check(len(value) == info.st_size)
        return value


def fixtures(root, tag, audio, count, fingerprint):
    check(1 <= count <= 75)
    clips = (read(root, 'shape.png'),)
    if audio:
        clips += (read(root, 'tone.wav', 256_000),)
    intent = read(root, tag + '.intent')
    request = read(root, tag + '.request', 200_000)
    reports = [read(root, tag + '.post.json')]
    reports.extend(read(root, f'{tag}.get.{i:02}.json') for i in range(count))
    artifact = read(root, tag + '.mp4', 2_000_000)
    final = read(root, tag + '.done')
    bundle = (*clips, intent, request, *reports, artifact, final)
    check(sha256(b''.join(sha256(raw).digest() for raw in bundle)).hexdigest() == fingerprint)
    log = json.loads(intent)
    check(log['route'] == 'ark-video' and log['body'] == sha256(request).hexdigest()
          and log['input'] == [sha256(raw).hexdigest() for raw in clips])
    lines = read(root, 'events.jsonl', 256_000).splitlines()
    check(len(lines) <= 384)
    events = [json.loads(line) for line in lines]
    rows = [e for e in events if e.get('name', '').split('.')[0] == tag]
    calls = [e for e in rows if e['phase'] == 'begin']
    replies = [e for e in rows if e['phase'] == 'receipt']
    check([e['method'] for e in calls] == ['POST'] + ['GET'] * count)
    check([e['name'] for e in calls] == [tag + '.post'] + [f'{tag}.get.{i:02}' for i in range(count)])
    check(log['created'] <= calls[0]['at'] and calls[0]['bytes'] == len(request))
    check([e['name'] for e in calls] == [e['name'] for e in replies if e['http'] == 200])
    check([e['state'] for e in replies] == [None] + ['running'] * (count - 1) + ['succeeded'])
    check([e['phase'] for e in rows if e['phase'] not in ('begin', 'receipt')] ==
          ['checked', 'finished', 'get_artifact', 'collected', 'verified'])
    check(json.loads(final)['sha256'] == sha256(artifact).hexdigest())
    return clips, json.loads(request), [json.loads(raw) for raw in reports], artifact


async def replay(root, tag):
    audio, count, fingerprint = CASES[tag]
    clips, expected, reports, movie = await run_local(fixtures, root, tag, audio, count, fingerprint)
    api = adapter('ark-video')
    prompt = expected['content'][0]['text']
    intent = MediaIntent('image_to_video', prompt, '480p', '16:9', duration_sec=4, enable_audio=audio)
    # Only the private deployment identifier is replaced by the test route.
    expected['model'] = api.route.upstream_id
    task = json.loads(reports[0]['bytes'])['id']
    terminal = json.loads(reports[-1]['bytes'])
    calls = []

    class Offline:
        async def send(self, route, request):
            index = len(calls)
            check(route == api.route and index < len(reports))
            if index == 0:
                check(request.method == 'POST' and request.path == TASKS and json.loads(request.body) == expected)
            else:
                check(request.method == 'GET' and request.path == TASKS + '/' + task and request.body is None)
            calls.append(request.method)
            return Response(reports[index]['status'], reports[index]['bytes'].encode())

    transport = Offline()
    receipt = await api.submit(intent, transport, clips=clips)
    check(receipt.state == 'accepted' and receipt.accepted.provider_task_id == task)
    for i in range(count):
        result = await api.query(receipt.accepted, transport, prompt=prompt, enable_audio=intent.enable_audio)
        check(result.accepted == receipt.accepted and result.incident is None and
              result.state == ('succeeded' if i + 1 == count else 'pending'))
    check(calls == ['POST'] + ['GET'] * count)
    check(terminal['generate_audio'] is audio and result.artifact == terminal['content']['video_url'])
    check(dict(result.usage)['total_tokens'] == terminal['usage']['total_tokens'] == 40594)
    check(terminal['model'] == 'doubao-seedance-2-0-260128' and terminal['duration'] == 4
          and terminal['ratio'] == '16:9' and terminal['resolution'] == '480p' and terminal['output_format'] == 'mp4')

    async def local(url, deadline, *, on_headers, on_chunk):
        check(url == result.artifact and monotonic() < deadline)
        on_headers(200, [(b'content-type', b'video/mp4'), (b'content-length', str(len(movie)).encode())])
        for start in range(0, len(movie), 65536):
            await on_chunk(movie[start:start + 65536])

    with (tempfile.TemporaryDirectory(dir=DATA) as tmp,
          patch.object(direct_outputs, 'download', side_effect=local) as get):
        digest = sha256(movie).hexdigest()
        options = dict(allowed_hosts=frozenset([urlsplit(result.artifact).hostname]), deadline=monotonic() + 25)
        output = await direct_outputs.collect_output(api, intent, result, Path(tmp), **options)
        check((output.width, output.height, output.frames, output.duration_us, output.has_audio)
              == (864, 496, 97, 4_041_667, audio))
        check(output.content_type == 'video/mp4' and output.size_bytes == len(movie)
              and output.sha256 == digest and await run_local(output.path.read_bytes) == movie)
        check(await direct_outputs.collect_output(api, intent, result, Path(tmp), expected_sha256=digest, **options) == output)
        check(get.await_count == 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-root', type=Path, required=True)
    root = parser.parse_args().evidence_root.absolute()
    with patch.object(socket.socket, 'connect', side_effect=AssertionError), \
            patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
        for tag in CASES:
            try:
                info = root.stat()
                check(root.resolve() == root and stat.S_ISDIR(info.st_mode)
                      and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
                asyncio.run(replay(root, tag))
            except Exception as exc:
                raise SystemExit(f'FAIL {tag} {type(exc).__name__}') from None
            print(f'PASS {tag} offline submit, {CASES[tag][1]} original queries, collection and replay')


if __name__ == '__main__':
    main()
