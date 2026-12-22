"""Isolated local ffmpeg fixtures, network doubles and optional private probe replay."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore, Event, get_ident
from time import monotonic
import unittest
from unittest.mock import patch

from shared.direct_media import Result
from shared.direct_outputs import collect_output, verify_output, CollectionError
from shared.media_routes import AcceptedRequest
from test_direct_media_adapters import adapter, intents


HOSTS = frozenset({"output.invalid"})
URL = "https://output.invalid/object?signature=private"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def generated(fmt, size="1024x1024", *, frames=1, audio=False):
    args = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=c=red:s={size}:r=24"]
    if audio:
        args.extend(["-f", "lavfi", "-i", "anullsrc", "-shortest"])
    args.extend(["-threads", "1", "-frames:v", str(frames)])
    if fmt == "mp4":
        args.extend(["-c:v", "libx264", "-bf", "0", "-movflags", "+frag_keyframe+empty_moov", "-f", "mp4"])
    else:
        args.extend(["-c:v", fmt, "-f", "image2pipe"])
    return subprocess.check_output([*args, "pipe:1"], timeout=10)


def response(mock, raw, content_type="image/jpeg", status=200, error=None):
    headers = {"Content-Type": content_type, "Content-Length": str(len(raw))}

    async def serve(url, deadline, *, on_headers, on_chunk):
        on_headers(status, [(k.lower().encode(), v.encode()) for k, v in headers.items()])
        await on_chunk(raw[:32])
        if error:
            raise error
        await on_chunk(raw[32:])

    mock.side_effect = serve
    return headers


class OutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = generated("png")
        cls.jpeg = generated("mjpeg", "2048x2048")

    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".data" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.diagnostics = self.enterContext(patch("shared.direct_outputs.report"))
        self.api = adapter("openai-image")
        self.intent = next(intents("openai-image"))
        self.result = Result("succeeded", artifact=self.png)

    def collect(self, result=None, **options):
        options.setdefault("deadline", monotonic() + 20)
        return asyncio.run(collect_output(self.api, self.intent, result or self.result, self.directory,
                              allowed_hosts=HOSTS, **options))

    def test_reject_unverified_or_wrong_identity_before_io(self):
        with patch("shared.direct_outputs.download") as mock:
            for state in ("unknown", "failed", "pending", "completed", "cancelled"):
                with self.assertRaises(CollectionError):
                    self.collect(replace(self.result, state=state))
            self.api = adapter("ark-video")
            self.intent = next(intents("ark-video"))
            for prior in (None, AcceptedRequest(self.api.route, "wrong", "task"),
                          AcceptedRequest(adapter("happywan").route, "request", "task")):
                with self.assertRaises(CollectionError) as error:
                    self.collect(Result("succeeded", accepted=prior, artifact=URL))
                self.assertEqual(error.exception.failure.side_effect_state, "unknown")
            mock.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_untrusted_location_never_connects(self):
        self.api = adapter("ark-image")
        self.intent = next(intents("ark-image"))
        with patch("shared.direct_outputs.download") as mock:
            for url in ("http://output.invalid/a", URL + "#fragment", "https://output.invalid.evil/a",
                        "https://me@output.invalid/file", "https://output.invalid:444/a",
                        "https://output.invalid/\nheader", "https://output.invalid/\\evil"):
                with self.assertRaises(CollectionError):
                    self.collect(Result("succeeded", artifact=url))
            mock.assert_not_called()

    def test_known_failed_bytes_and_timeout_leave_no_file(self):
        for data in (b"", self.png[:48], self.jpeg, self.png + b"extra", generated("png", "512x512")):
            with self.assertRaises(CollectionError) as raised:
                self.collect(replace(self.result, artifact=data))
            self.assertEqual(raised.exception.failure.side_effect_state, "completed")
        with self.assertRaises(CollectionError):
            self.collect(expected_sha256="0" * 64)
        with self.assertRaises(CollectionError):
            self.collect(deadline=monotonic() - 1)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_replay_and_races_never_replace_existing_content(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            left, right = executor.map(lambda _: self.collect(), range(2))
        self.assertEqual(left, right)
        self.assertEqual((left.width, left.height, left.frames, left.duration_us, left.has_audio),
                         (1024, 1024, 1, 0, False))
        self.assertEqual((left.size_bytes, left.sha256), (len(self.png), digest(self.png)))
        self.assertEqual(left.path.stat().st_mode & 0o777, 0o600)
        inode = left.path.stat().st_ino
        left.path.write_bytes(b"other")
        with self.assertRaises(CollectionError):
            self.collect()
        self.assertEqual(left.path.stat().st_ino, inode)
        self.assertEqual(left.path.read_bytes(), b"other")

    def test_private_regular_file_required(self):
        original = self.collect()
        def verify(path):
            return verify_output(self.api, self.intent, path, deadline=monotonic() + 10,
                                 expected_sha256=original.sha256)
        self.assertEqual(verify(original.path), original)
        alias = self.directory / "alias"
        alias.symlink_to(original.path)
        with self.assertRaises(CollectionError):
            verify(alias)
        alias.unlink()
        os.link(original.path, alias)
        with self.assertRaises(CollectionError):
            verify(original.path)
        alias.unlink()
        original.path.chmod(0o644)
        with self.assertRaises(CollectionError):
            verify(original.path)

    def test_one_signed_download_then_offline_recovery(self):
        self.api = adapter("ark-image")
        self.intent = next(intents("ark-image"))
        item = Result("succeeded", artifact=URL)
        with patch("shared.direct_outputs.download") as mock:
            response(mock, self.jpeg)
            first = self.collect(item)
            self.assertEqual(self.collect(item, expected_sha256=first.sha256), first)
            mock.assert_called_once()
            mock.assert_awaited_once()
            self.assertEqual(mock.call_args.args[0], URL)
            self.assertEqual(set(mock.call_args.kwargs), {"on_headers", "on_chunk"})
            self.assertEqual(first.content_type, "image/jpeg")

    def test_transport_rejection_size_and_interruption(self):
        self.api = adapter("ark-image")
        self.intent = next(intents("ark-image"))
        for status, changes in ((302, {}), (404, {}), (200, {"Content-Type": "text/html"}),
                                (200, {"Content-Length": "999999999"}), (200, {"Content-Encoding": "gzip"}),
                                (200, {"Content-Length": str(len(self.jpeg) + 1)})):
            with patch("shared.direct_outputs.download") as mock:
                headers = response(mock, self.jpeg, status=status)
                headers.update(changes)
                with self.assertRaises(CollectionError) as raised:
                    self.collect(Result("succeeded", artifact=URL))
                self.assertNotIn("private", str(raised.exception.failure.public()))
                mock.assert_called_once()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_download_exception_is_private_and_does_not_resubmit(self):
        self.api = adapter("ark-image")
        self.intent = next(intents("ark-image"))
        for error, issue in ((OSError(URL), "network"), (TimeoutError(URL), "timeout")):
            with patch("shared.direct_outputs.download") as mock:
                response(mock, self.jpeg, error=error)
                with self.assertRaises(CollectionError) as raised:
                    self.collect(Result("succeeded", artifact=URL))
                self.assertEqual(raised.exception.issue, issue)
                self.assertNotIn("signature", repr(self.diagnostics.call_args))
                self.assertNotIn("signature", repr(raised.exception.failure.public()))
                mock.assert_awaited_once()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_reference_audio_delivery_requires_audible_stereo_at_the_expected_rate(self):
        self.api = adapter("happywan")
        self.intent = replace(next(intents("happywan")), mode="reference_to_video", enable_audio=True)
        item = Result("succeeded", accepted=AcceptedRequest(self.api.route, "request", "original"), artifact=URL)
        for i, source in enumerate((None, "anullsrc=r=48000", "sine=sample_rate=32000", "sine=sample_rate=48000")):
            path = self.directory / f"generated{i}.mp4"
            args = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=854x480:r=24"]
            if source:
                args.extend(["-f", "lavfi", "-i", source, "-c:a", "aac", "-ac", "2"])
            subprocess.run([*args, "-t", "2", "-c:v", "libx264", "-threads", "1", str(path)],
                           timeout=10, check=True)
            with self.subTest(source=source), patch("shared.direct_outputs.download") as mock:
                response(mock, path.read_bytes(), "video/mp4")
                if i == 3:
                    self.assertTrue(self.collect(item).has_audio)
                else:
                    with self.assertRaises(CollectionError):
                        self.collect(item)

    def test_full_video_duration_dimensions_frames_and_no_sound(self):
        self.api = adapter("happywan")
        self.intent = next(intents("happywan"))
        item = Result("succeeded", accepted=AcceptedRequest(self.api.route, "request", "original"), artifact=URL)
        data = generated("mp4", "854x480", frames=49)
        for bad in (generated("mp4", "854x480", frames=49, audio=True),
                    generated("mp4", "854x480", frames=47), generated("mp4", "864x496", frames=49),
                    data[:-20]):
            with patch("shared.direct_outputs.download") as mock:
                response(mock, bad, "video/mp4")
                with self.assertRaises(CollectionError):
                    self.collect(item)
        with patch("shared.direct_outputs.download") as mock:
            response(mock, data, "video/mp4")
            output = self.collect(item)
        self.assertEqual((output.width, output.height, output.frames, output.duration_us, output.has_audio),
                         (854, 480, 49, 2_041_667, False))
        self.assertEqual(output.sha256, digest(data))

    def test_output_budget_blocks_before_download_or_decoding(self):
        with patch("shared.direct_outputs._SLOTS") as slots, patch("shared.direct_outputs.subprocess.Popen") as run:
            slots.acquire.return_value = False
            with self.assertRaises(CollectionError) as error:
                self.collect()
            self.assertEqual(error.exception.issue, "busy")
            slots.release.assert_not_called()
            run.assert_not_called()


    def test_combined_probe_output_cap_and_timeout_leave_no_link(self):
        spawn = subprocess.Popen
        for script, issue in (("import os,time;os.write(1,b'x'*65537);time.sleep(10)", "format"),
                              ("import os,time;os.write(1,b'x'*50000);os.write(2,b'y'*20000);time.sleep(10)", "format"),
                              ("import os,time;os.close(1);os.close(2);time.sleep(10)", "timeout")):
            procs = []
            def substitute(argv, **kwargs):
                self.assertEqual(argv[:4], ["prlimit", "--as=1073741824", "--", "ffprobe"])
                self.assertTrue(kwargs["start_new_session"])
                self.assertEqual(len(kwargs["pass_fds"]), 1)
                proc = spawn([sys.executable, "-c", script], **kwargs)
                procs.append(proc)
                return proc
            with patch("shared.direct_outputs.subprocess.Popen", substitute):
                with self.assertRaises(CollectionError) as error:
                    self.collect(deadline=monotonic()+.7)
            self.assertEqual(error.exception.issue, issue)
            self.assertEqual(len(procs), 1)
            self.assertIsNotNone(procs[0].returncode)
            self.assertTrue(procs[0].stdout.closed and procs[0].stderr.closed)
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_cancel_during_start_and_wait_reaps_group_before_reuse(self):
        from shared import direct_outputs
        spawn = subprocess.Popen

        async def case(delay_start):
            loop = asyncio.get_running_loop()
            started, release, processes = asyncio.Event(), Event(), []
            def substitute(argv, **kwargs):
                proc = spawn([sys.executable, "-c", "import time;time.sleep(20)"], **kwargs)
                processes.append(proc)
                loop.call_soon_threadsafe(started.set)
                if delay_start:
                    release.wait(timeout=3)
                return proc
            with patch.object(subprocess, "Popen", substitute), \
                    patch.object(direct_outputs.process, "kill_group", wraps=direct_outputs.process.kill_group) as kill:
                task = asyncio.create_task(collect_output(self.api, self.intent, self.result, self.directory,
                                           allowed_hosts=HOSTS, deadline=monotonic()+10))
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    if not delay_start:
                        await asyncio.sleep(.04)
                    for _ in range(3):
                        task.cancel()
                        await asyncio.sleep(0)
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
                self.assertEqual(len(processes), 1)
                self.assertIs(kill.call_args.args[0], processes[0])
                self.assertLess(processes[0].returncode, 0)
                self.assertTrue(processes[0].stdout.closed and processes[0].stderr.closed)
                self.assertEqual(list(self.directory.iterdir()), [])

        for starting in (True, False):
            asyncio.run(case(starting))
        self.assertEqual(self.collect().sha256, digest(self.png))

    def test_one_probe_slot_covers_process_cleanup_not_file_pool(self):
        from shared import direct_local
        spawn = subprocess.Popen

        async def case():
            started, loop, procs = asyncio.Event(), asyncio.get_running_loop(), []
            def substitute(argv, **kwargs):
                proc = spawn([sys.executable, "-c", "import time;time.sleep(20)"], **kwargs)
                procs.append(proc)
                loop.call_soon_threadsafe(started.set)
                return proc
            def collecting(seconds):
                return collect_output(self.api, self.intent, self.result, self.directory,
                                      allowed_hosts=HOSTS, deadline=monotonic()+seconds)

            with ThreadPoolExecutor(max_workers=1) as files, \
                    patch.dict(direct_local._POOLS, file=files), \
                    patch.dict(direct_local._IO, verify=BoundedSemaphore(1)), \
                    patch.object(subprocess, "Popen", substitute):
                first = asyncio.create_task(collecting(5))
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    worker = await asyncio.wait_for(direct_local.run_local(get_ident), timeout=1)
                    self.assertNotEqual(worker, get_ident())
                    with self.assertRaises(CollectionError) as error:
                        await collecting(.15)
                    self.assertEqual(error.exception.issue, "timeout")
                    self.assertEqual(len(procs), 1)
                    self.assertIsNone(procs[0].returncode)
                finally:
                    first.cancel()
                    await asyncio.gather(first, return_exceptions=True)
                self.assertLess(procs[0].returncode, 0)
                async with direct_local.limit_io("verify", monotonic() + .5):
                    self.assertEqual(list(self.directory.iterdir()), [])

        asyncio.run(case())

    def test_hash_and_progress_use_distinct_off_loop_calls(self):
        from shared import direct_outputs
        observed = {}
        hashing = direct_outputs._hash_file
        def hashed(*args):
            observed["hash"] = get_ident()
            return hashing(*args)
        def before():
            observed["progress"] = get_ident()
        with patch.object(direct_outputs, "_hash_file", hashed), \
                patch.object(direct_outputs, "run_sql", side_effect=direct_outputs.run_sql) as sql:
            self.collect(before_verify=before)
            sql.assert_awaited_once_with(before)
        self.assertNotEqual(observed["hash"], get_ident())
        self.assertNotEqual(observed["progress"], get_ident())


def replay_fixtures(root):
    from check_media_probe_evidence import FILES, fixture

    routes = {"G1": "openai-image", "A1": "ark-image", "A2": "ark-video", "H1": "happywan", "PV": "pixverse-v7"}
    for case, (alias, _, width, height, seconds, frames, expected) in FILES.items():
        name = routes[case[:2]]
        index = {"G1.2": 1, "G1.3": 2, "G1.4": 3, "G1.5": 4, "A1-T2": 1, "A1-E1": 2}.get(case, 0)
        path = fixture(root, alias + ("/PVT1.mp4" if case == "PVT1" else "/artifact"), 50_000_000)
        output = verify_output(adapter(name), tuple(intents(name))[index], path, deadline=monotonic() + 20,
                               expected_sha256=expected)
        if (output.sha256 != expected or output.has_audio or output.width != width or output.height != height
                or output.frames != (frames or 1) or output.duration_us != (seconds * 1_000_000 + 41667 if seconds else 0)):
            raise AssertionError("unexpected fixture metadata " + case)
    print(f"PASS {len(FILES)} verified local artifacts, no network")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    replay_fixtures(parser.parse_args().evidence_root.resolve())
