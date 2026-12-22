"""Offline media fixtures for exact long-form direct output validation."""
import asyncio
from dataclasses import replace
import hashlib
from pathlib import Path
import subprocess
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from shared import direct_outputs as outputs
from shared.direct_media import MediaIntent
from test_direct_media_adapters import adapter


def intent(seconds, audio, mode="text_to_video"):
    return MediaIntent(mode, "private still life", "480p", "16:9", duration_sec=seconds,
                       enable_audio=audio)


class LongOutputs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1] / ".data" / "tmp"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=root)
        cls.addClassCleanup(folder.cleanup)
        cls.paths = {}
        for key, seconds, audio in (("silent", 45, None), ("music", 22, "sine=sample_rate=48000"),
                                    ("zero", 22, "anullsrc=r=48000")):
            path = Path(folder.name) / (key + ".mp4")
            args = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi",
                    "-i", "color=c=blue:s=854x480:r=24"]
            if audio:
                # The last block alone is silent for both audio fixtures.
                args += ["-f", "lavfi", "-i", audio, "-c:a", "aac", "-ac", "2",
                         "-af", "volume=enable='gt(t,1)':volume=0"]
            subprocess.run([*args, "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
                            "-threads", "1", str(path)], timeout=25, check=True)
            path.chmod(0o600)
            cls.paths[key] = path, hashlib.sha256(path.read_bytes()).hexdigest()

    def setUp(self):
        self.api = adapter("happywan")
        self.enterContext(patch.object(outputs, "report"))

    def verify(self, key, expected):
        path, digest = self.paths[key]
        return outputs.verify_output(self.api, expected, path, expected_sha256=digest,
                                     deadline=monotonic() + 20)

    def test_long_silent_and_sound_share_deadline_and_keep_output_cap(self):
        for key, seconds, audio in (("silent", 45, False), ("music", 22, True)):
            calls = []
            probe = outputs._probe

            async def observe(argv, fd, deadline, *, output_limit=65536):
                self.assertEqual(output_limit, 65536)
                data = await probe(argv, fd, deadline, output_limit=output_limit)
                self.assertLessEqual(len(data), 65536)
                calls.append((argv[3], deadline))
                return data

            with self.subTest(key=key), patch.object(outputs, "_probe", observe):
                result = self.verify(key, intent(seconds, audio))
                self.assertEqual([kind for kind, _ in calls], ["ffprobe", "ffprobe"] + ["ffmpeg"] * int(audio))
                self.assertEqual(len({end for _, end in calls}), 1)
                self.assertEqual((result.duration_us, result.frames, result.has_audio),
                                 (seconds * 10**6, seconds * 24, audio))

    def test_an_audio_stream_without_sound_is_not_delivery(self):
        with self.assertRaises(outputs.CollectionError) as caught:
            self.verify("zero", intent(22, True))
        self.assertEqual(caught.exception.issue, "spec")

    def test_original_duration_and_sound_must_match(self):
        for key, seconds, audio in (("silent", 22, True), ("music", 45, False)):
            with self.subTest(key=key), self.assertRaises(outputs.CollectionError):
                self.verify(key, intent(seconds, audio))

    def test_compact_frame_validation_checks_every_timestamp_and_size(self):
        spec = outputs._spec(self.api, intent(45, False))
        end = monotonic() + 20
        with self.paths["silent"][0].open("rb") as source:
            fd = source.fileno()
            data = asyncio.run(outputs._measure(fd, spec, end))
            for field, value in (("width", 852), ("height", 482), ("best_effort_timestamp_time", "0.041667")):
                with self.subTest(field=field), patch.dict(data["frames"][888], {field: value}), \
                        patch.object(outputs, "_measure", return_value=data), \
                        self.assertRaises(outputs.CollectionError) as caught:
                    asyncio.run(outputs._decode(fd, spec, end))
                self.assertEqual(caught.exception.issue, "spec")

    def test_malformed_second_probe_and_incomplete_stats_fail_closed(self):
        spec = outputs._spec(self.api, intent(22, True))
        end = monotonic() + 20
        with self.paths["music"][0].open("rb") as source:
            fd = source.fileno()
            with patch.object(outputs, "_probe", side_effect=[b'{}', b'video,0.00,854\n']), \
                    self.assertRaises(outputs.CollectionError):
                asyncio.run(outputs._decode(fd, spec, end))
            data = asyncio.run(outputs._measure(fd, spec, end))
            with patch.object(outputs, "_measure", return_value=data), \
                    patch.object(outputs, "_probe", return_value=b'lavfi.astats.Overall.Min_level=1.000000\n'), \
                    self.assertRaises(outputs.CollectionError):
                asyncio.run(outputs._decode(fd, spec, end))

    def test_design_reference_uses_exact_single_image_profile(self):
        api = adapter("ark-video")
        original = intent(4, False, "design_to_video")
        spec = outputs._spec(api, original)
        self.assertEqual((spec.width, spec.height, spec.seconds, spec.audio_rates), (864, 496, 4, ()))
        for bad in (replace(original, enable_audio=True), replace(original, duration_sec=8)):
            with self.assertRaises(outputs.CollectionError):
                outputs._spec(api, bad)

    def test_ark_five_second_text_audio_has_two_measured_rates_only(self):
        api = adapter("ark-video")
        expected = intent(5, True)
        self.assertEqual(outputs._spec(api, expected).audio_rates, (32000, 44100))
        self.assertEqual(outputs._spec(self.api, intent(22, True)).audio_rates, (48000,))
        for rate, source, accepted in ((32000, "sine", True), (44100, "sine", True),
                                       (48000, "sine", False), (44100, "anullsrc", False)):
            with self.subTest(rate=rate, source=source):
                path = self.paths["music"][0].with_name(f"ark-{source}-{rate}.mp4")
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi",
                                "-i", "color=c=blue:s=864x496:r=24", "-f", "lavfi",
                                "-i", f"{source}=sample_rate={rate}", "-c:a", "aac", "-ac", "2",
                                "-t", "5", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                                str(path)], timeout=20, check=True)
                path.chmod(0o600)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                def verify():
                    return outputs.verify_output(api, expected, path, expected_sha256=digest,
                                                 deadline=monotonic() + 20)
                if accepted:
                    self.assertTrue(verify().has_audio)
                else:
                    with self.assertRaises(outputs.CollectionError):
                        verify()
