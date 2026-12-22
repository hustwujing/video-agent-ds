"""Replay two private, synthetic HappyWan inline-reference probes without a network."""

import argparse
import asyncio
import base64
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from check_media_probe_evidence import fixture
from shared.direct_local import run_local
from shared.direct_media import MediaIntent
from shared.direct_outputs import collect_output
from test_direct_media_adapters import Response, adapter


INPUTS = (
    ("video.mp4", "video/mp4", 84099, "dd9197b815f0db70595542842f7b10315abb9dcc53c8f229883bfb9ecf47fea3"),
    ("audio.wav", "audio/wav", 192044, "582e91c5a7a6c0f495104f4fa6341e2f8f2980ff320dbb3ed17c95ff0db35449"),
)
CASES = {
    "D1": (16, 676252, "e83d3e2136108fbb5c92a02f0aef081c39b06f09faadbdde592c5506e429bb0f"),
    "D2": (9, 615825, "47df88f0e23594d150f2a59a9a7b59b5683c068c51b47b09d1cc4f34f4cf1893"),
}
USAGE = dict(duration=4, SR=480, video_count=1, output_video_duration=2, input_video_duration=2, fps=24)


def read(root, name, limit=65536):
    with fixture(root, name, limit).open("rb") as source:
        data = source.read(limit + 1)
    assert 0 < len(data) <= limit
    return data


def evidence(root, case):
    count, size, digest = CASES[case]
    lines = read(root, "events.ndjson").splitlines()
    assert len(lines) <= 150
    rows = [r for r in map(json.loads, lines) if r["stage"].startswith(case + " ")]
    stages = ["post", "post response", "accepted", *(["get"] * count), "download"]
    assert [r["stage"] for r in rows] == [case + " " + stage for stage in stages]
    assert rows[1]["status"] == rows[-1]["status"] == 200 and rows[-1]["size"] == size
    assert all(a["elapsed"] <= b["elapsed"] for a, b in zip(rows, rows[1:]))
    queries = []
    for index, row in enumerate(rows[3:-1], 1):
        state = "SUCCEEDED" if index == count else "RUNNING"
        assert (row["n"], row["status"], row["state"]) == (index, 200, state)
        queries.append(read(root, f"{case}/get{index:02}.json"))

    record = json.loads(read(root, case + "/intent.json"))
    assert record["case"] == case and record["trace"]
    audio = case == "D1"
    intent = MediaIntent("reference_to_video", record["prompt"], "480p", "16:9", duration_sec=2, enable_audio=audio)
    params = dict(reference_task_type="reference", resolution="480P", ratio="16:9", duration=2,
                  audio=audio, output_format="mp4", watermark=False)
    assert record["parameters"] == params
    media, clips = [], []
    for name, mime, length, expected in INPUTS[:1 + int(audio)]:
        data = read(root, name, length)
        assert len(data) == length and sha256(data).hexdigest() == expected
        kind = "reference_" + mime.split("/")[0]
        assert record["inputs"][len(media)] == dict(type=kind, sha=expected)
        media.append(dict(type=kind, url=f"data:{mime};base64," + base64.b64encode(data).decode("ascii")))
        clips.append(data)
    assert len(record["inputs"]) == len(media)
    payload = dict(model="happywan", input=dict(prompt=intent.prompt, media=media), parameters=params)
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert sha256(canonical).hexdigest() == record["request_sha"]
    output = read(root, case + "/result.mp4", size)
    assert len(output) == size and sha256(output).hexdigest() == digest
    return intent, tuple(clips), canonical, read(root, case + "/post.json"), queries, output


async def collect(api, intent, result, output, digest):
    async def serve(url, deadline, *, on_headers, on_chunk):
        assert url == result.artifact and monotonic() < deadline
        on_headers(200, [(b"content-type", b"video/mp4"), (b"content-length", str(len(output)).encode())])
        for offset in range(0, len(output), 65536):
            await on_chunk(output[offset:offset + 65536])

    tmp = ROOT / ".data" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=tmp) as directory, patch("shared.direct_outputs.download", side_effect=serve) as fetch:
        options = dict(allowed_hosts=frozenset({urlsplit(result.artifact).hostname}), deadline=monotonic() + 20)
        file = await collect_output(api, intent, result, Path(directory), **options)
        assert (file.size_bytes, file.sha256, file.content_type) == (len(output), digest, "video/mp4")
        assert (file.width, file.height, file.frames, file.duration_us) == (854, 480, 49, 2041667)
        assert file.has_audio is intent.enable_audio
        restored = await collect_output(api, intent, result, Path(directory), expected_sha256=digest, **options)
        assert restored == file and fetch.call_count == fetch.await_count == 1


async def replay(root, case):
    stage = "evidence"
    try:
        intent, clips, canonical, post, queries, output = await run_local(evidence, root, case)
        stage = "submit"
        api = adapter("happywan")
        transport = Mock(send=AsyncMock(return_value=Response(200, post)))
        result = await api.submit(intent, transport, clips=clips)
        assert transport.send.call_count == transport.send.await_count == 1
        route, request = transport.send.await_args.args
        assert route == api.route and request.method == "POST"
        assert request.path == "/services/aigc/video-generation/video-synthesis"
        assert json.dumps(json.loads(request.body), ensure_ascii=False, separators=(",", ":")).encode() == canonical
        receipt = json.loads(post)["output"]
        assert receipt["task_status"] == "PENDING" and result.state == "accepted" and not result.incident
        accepted = result.accepted
        assert accepted.provider_task_id == receipt["task_id"]
        for index, body in enumerate(queries, 1):
            stage = f"query-{index}"
            envelope = json.loads(body)
            final = index == len(queries)
            status = envelope["output"]
            assert envelope["model"] == "happywan" and status["task_id"] == accepted.provider_task_id
            assert status["task_status"] == ("SUCCEEDED" if final else "RUNNING")
            transport.send.return_value = Response(200, body)
            result = await api.query(accepted, transport, prompt=intent.prompt, enable_audio=intent.enable_audio)
            assert transport.send.call_count == transport.send.await_count == 1 + index
            route, request = transport.send.await_args.args
            assert route == api.route and request.method == "GET" and request.body is None
            assert request.path == "/tasks/" + accepted.provider_task_id
            assert result.accepted == accepted and not result.incident
            assert result.state == ("succeeded" if final else "pending")
        assert status["output_format"] == "mp4" and status["video_url"] == result.artifact
        assert status["orig_prompt"] == intent.prompt
        assert envelope["usage"] == dict(USAGE, dynamic_range="sdr", ratio="16:9")
        assert dict(result.usage) == {k.lower(): v for k, v in USAGE.items()}
        stage = "collection"
        await collect(api, intent, result, output, CASES[case][2])
    except Exception:
        raise SystemExit(f"FAIL H1-{case} {stage}") from None


async def main(root):
    with (patch("socket.getaddrinfo", side_effect=AssertionError),
          patch("socket.socket.connect", side_effect=AssertionError),
          patch("shared.direct_outputs.report")):
        for case in CASES:
            await replay(root, case)
    print("PASS H1-D1/D2 offline, 2 submissions, 25 original-task queries, 2 files collected and restored")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    if not __debug__:
        raise SystemExit("run without -O")
    asyncio.run(main(parser.parse_args().evidence_root.absolute()))
