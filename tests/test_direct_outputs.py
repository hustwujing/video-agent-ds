"""Isolated local ffmpeg fixtures, network doubles and optional private probe replay."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
from io import BytesIO
import os
from pathlib import Path
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import MagicMock, patch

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


def response(mock, raw, content_type="image/jpeg", status=200):
    client = MagicMock()
    mock.return_value.__enter__.return_value = client, "/object"
    reply = client.getresponse.return_value.__enter__.return_value
    reply.status = status
    headers = {"Content-Type": content_type, "Content-Length": str(len(raw))}
    reply.getheader.side_effect = headers.get
    reply.read.side_effect = BytesIO(raw).read
    return client, headers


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
        return collect_output(self.api, self.intent, result or self.result, self.directory,
                              allowed_hosts=HOSTS, **options)

    def test_reject_unverified_or_wrong_identity_before_io(self):
        with patch("shared.direct_outputs.connection") as mock:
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
        with patch("shared.direct_outputs.connection") as mock:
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
        with patch("shared.direct_outputs.connection") as mock:
            client, _ = response(mock, self.jpeg)
            first = self.collect(item)
            self.assertEqual(self.collect(item, expected_sha256=first.sha256), first)
            mock.assert_called_once()
            client.request.assert_called_once()
            args, kwargs = client.request.call_args
            self.assertEqual(args[:2], ("GET", "/object?signature=private"))
            self.assertNotIn("Authorization", kwargs["headers"])
            self.assertEqual(first.content_type, "image/jpeg")

    def test_transport_rejection_size_and_interruption(self):
        self.api = adapter("ark-image")
        self.intent = next(intents("ark-image"))
        for status, changes in ((302, {}), (404, {}), (200, {"Content-Type": "text/html"}),
                                (200, {"Content-Length": "999999999"}), (200, {"Content-Encoding": "gzip"}),
                                (200, {"Content-Length": str(len(self.jpeg) + 1)})):
            with patch("shared.direct_outputs.connection") as mock:
                _, headers = response(mock, self.jpeg, status=status)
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
            with patch("shared.direct_outputs.connection") as mock:
                client, _ = response(mock, self.jpeg)
                reply = client.getresponse.return_value.__enter__.return_value
                reply.read.side_effect = [self.jpeg[:32], error]
                with self.assertRaises(CollectionError) as raised:
                    self.collect(Result("succeeded", artifact=URL))
                self.assertEqual(raised.exception.issue, issue)
                self.assertNotIn("signature", repr(self.diagnostics.call_args))
                self.assertNotIn("signature", repr(raised.exception.failure.public()))
                client.request.assert_called_once()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_full_video_duration_dimensions_frames_and_no_sound(self):
        self.api = adapter("happywan")
        self.intent = next(intents("happywan"))
        item = Result("succeeded", accepted=AcceptedRequest(self.api.route, "request", "original"), artifact=URL)
        data = generated("mp4", "854x480", frames=49)
        for bad in (generated("mp4", "854x480", frames=49, audio=True),
                    generated("mp4", "854x480", frames=47), generated("mp4", "864x496", frames=49),
                    data[:-20]):
            with patch("shared.direct_outputs.connection") as mock:
                response(mock, bad, "video/mp4")
                with self.assertRaises(CollectionError):
                    self.collect(item)
        with patch("shared.direct_outputs.connection") as mock:
            response(mock, data, "video/mp4")
            output = self.collect(item)
        self.assertEqual((output.width, output.height, output.frames, output.duration_us, output.has_audio),
                         (854, 480, 49, 2_041_667, False))
        self.assertEqual(output.sha256, digest(data))

    def test_output_budget_blocks_before_download_or_decoding(self):
        with patch("shared.direct_outputs._SLOTS") as slots, patch("shared.direct_outputs.process.run") as run:
            slots.acquire.return_value = False
            with self.assertRaises(CollectionError) as error:
                self.collect()
            self.assertEqual(error.exception.issue, "busy")
            slots.release.assert_not_called()
            run.assert_not_called()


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
