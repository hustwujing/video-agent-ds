"""Tests use only isolated files and the real bounded local storage helper."""

import asyncio
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from shared import direct_archive as archive
from shared.direct_archive import archive_output, archive_result, restore_result
from shared.direct_execution import Attempt
from shared.direct_media import Result
from shared.direct_outputs import collect_output
from shared.errors import OperationError
from shared.media_routes import AcceptedRequest
from shared.objects import ObjectStore
from test_direct_media_adapters import adapter, intents, SCOPE
from test_direct_outputs import generated, URL


def end():
    return monotonic() + 15


def resumed(ref, accepted=None, scope=SCOPE):
    return Attempt(False, "completed", scope, accepted, ref, False, None)


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = Result("succeeded", artifact=generated("png"), usage=(("total_tokens", 12),), elapsed_ms=10)

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"XIAOBAI_BOS_BUCKET": ""}))
        root = Path(__file__).resolve().parents[1] / ".data" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.store = ObjectStore()
        self.store.local = self.directory / "objects"
        self.events = self.enterContext(patch("shared.storyboard_storage.obs.event"))
        self.errors = self.enterContext(patch("shared.direct_archive.report"))

    def save(self, result):
        return archive_result(self.store, self.directory, SCOPE, result, deadline=end())

    def load(self, attempt):
        return restore_result(self.store, self.directory, attempt, deadline=end())

    def test_disabled_worker_has_no_transfer_slots(self):
        root = Path(__file__).resolve().parents[1]
        script = """
from shared import direct_archive, direct_inputs, direct_media_http, direct_outputs
for slots in (direct_archive._SLOTS, direct_inputs._SLOTS, direct_media_http._RESOLVERS, direct_outputs._SLOTS):
    if slots.acquire(blocking=False):
        raise RuntimeError('disabled worker has a transfer slot')
"""
        subprocess.run([sys.executable, '-B', '-c', script], cwd=root, check=True, timeout=10,
                       env={**os.environ, 'XIAOBAI_MEDIA_WORKER_COUNT': '0'})

    def test_invalid_or_changed_binding_denied(self):
        with patch("shared.direct_archive.storyboard_storage.run") as run:
            for result in (Result("unknown"), Result("succeeded"), Result("succeeded", artifact="http://invalid"),
                           Result("succeeded", artifact=URL,
                                  accepted=AcceptedRequest(adapter("ark-video").route, "wrong", "original"))):
                with self.assertRaises(OperationError):
                    self.save(result)
            for ref in ("v1.bad.1", "v1." + "f"*64 + ".999999999", None):
                with self.assertRaises(OperationError):
                    self.load(resumed(ref))
            with self.assertRaises(OperationError):
                archive_result(self.store, self.directory, SCOPE, self.image, deadline=monotonic() - 1)
            run.assert_not_called()

    def test_lost_transfer_or_modified_object_cannot_publish(self):
        with patch("shared.direct_archive.storyboard_storage.run", side_effect=TimeoutError(URL)) as run:
            with self.assertRaises(OperationError) as error:
                self.save(self.image)
            self.assertEqual(error.exception.failure.side_effect_state, "completed")
            self.assertNotIn("signature", str(error.exception.failure.public()))
            self.assertNotIn("signature", repr(self.errors.call_args))
            run.assert_called_once()
        ref = self.save(self.image)
        path = self.store.local / self.store.key({"sha256": ref.split(".")[1]})
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(OperationError):
            self.load(resumed(ref))

    def test_real_storage_round_trip_and_scope_guard(self):
        ref = self.save(self.image)
        self.assertRegex(ref, r"^v1\.[a-f0-9]{64}\.[1-9][0-9]+$")
        self.assertEqual(self.save(self.image), ref)
        self.assertEqual(self.load(resumed(ref)), self.image)
        with self.assertRaises(OperationError):
            self.load(resumed(ref, scope=replace(SCOPE, owner="someone")))
        with self.assertRaises(OperationError):
            self.load(replace(resumed(ref), state="accepted"))
        self.assertEqual(list(self.directory.iterdir()), [self.store.local])

    def test_no_bucket_async_worker_uses_only_isolated_helper(self):
        async def exercise():
            ref = await archive.async_archive_result(self.store, self.directory, SCOPE, self.image, deadline=end())
            result = await archive.async_restore_result(self.store, self.directory, resumed(ref), deadline=end())
            self.assertEqual(result, self.image)
            output = await collect_output(adapter("openai-image"), next(intents("openai-image")), result,
                                          self.directory, allowed_hosts=frozenset(), deadline=end())
            media = await archive.async_archive_output(self.store, output, deadline=end())
            self.assertEqual(media["sha256"], output.sha256)

        with patch.object(archive, "run_storage", wraps=archive.run_storage) as local, \
                patch.object(archive, "transfer", side_effect=AssertionError("network")) as network:
            asyncio.run(exercise())
            self.assertEqual([call.args[0] for call in local.await_args_list],
                             [archive_result, restore_result, archive_output])
            network.assert_not_called()

    def test_sensitive_locator_stays_private_and_bound_to_original(self):
        prior = AcceptedRequest(adapter("happywan").route, SCOPE.request, "original")
        item = Result("succeeded", artifact=URL, accepted=prior)
        ref = self.save(item)
        self.assertEqual(self.load(resumed(ref, prior)), item)
        with self.assertRaises(OperationError):
            self.load(resumed(ref, replace(prior, provider_task_id="wrong")))
        self.assertNotIn("signature", repr(self.events.call_args_list))
        self.assertNotIn("signature", repr(self.errors.call_args_list))
        self.assertNotIn("signature", ref)

    def test_only_verified_local_bytes_are_published(self):
        output = asyncio.run(collect_output(adapter("openai-image"), next(intents("openai-image")), self.image,
                                self.directory, allowed_hosts=frozenset(), deadline=end()))
        ref = archive_output(self.store, output, deadline=end())
        self.assertEqual(ref, {"sha256": hashlib.sha256(self.image.artifact).hexdigest(),
                               "size": len(self.image.artifact)})
        output.path.write_bytes(bytes(output.size_bytes))
        with patch("shared.direct_archive.storyboard_storage.run") as run:
            with self.assertRaises(OperationError):
                archive_output(self.store, output, deadline=end())
            run.assert_not_called()


def replay_local(root):
    from check_media_probe_evidence import FILES, fixture
    from test_direct_outputs import HOSTS, response

    scratch = Path(__file__).resolve().parents[1] / ".data" / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    routes = {"G1": "openai-image", "A1": "ark-image", "A2": "ark-video", "H1": "happywan", "PV": "pixverse-v7"}
    for case, (alias, codec, _, _, seconds, _, expected) in FILES.items():
        name = routes[case[:2]]
        index = {"G1.2": 1, "G1.3": 2, "G1.4": 3, "G1.5": 4, "A1-T2": 1, "A1-E1": 2}.get(case, 0)
        path = fixture(root, alias + ("/PVT1.mp4" if case == "PVT1" else "/artifact"), 50_000_000)
        api = adapter(name)
        prior = AcceptedRequest(api.route, SCOPE.request, "123") if seconds else None
        raw = path.read_bytes()
        original = Result("succeeded", accepted=prior, artifact=raw if codec == "png" else URL)
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            directory = Path(tmp)
            store = ObjectStore()
            if store.bucket:
                raise AssertionError("isolated storage required")
            store.local = directory / "objects"
            ref = archive_result(store, directory, SCOPE, original, deadline=end())
            result = restore_result(store, directory, resumed(ref, prior), deadline=end())
            if result != original:
                raise AssertionError("unexpected receipt " + case)
            with patch("shared.direct_outputs.download") as mock:
                response(mock, raw, "video/mp4" if seconds else "image/jpeg")
                output = asyncio.run(collect_output(api, tuple(intents(name))[index], result, directory,
                                        allowed_hosts=HOSTS, deadline=end()))
                if mock.call_count != (0 if codec == "png" else 1):
                    raise AssertionError("unexpected download count " + case)
            stored = archive_output(store, output, deadline=end())
            if stored != {"sha256": expected, "size": len(raw)}:
                raise AssertionError("unexpected archive " + case)
    print(f"PASS {len(FILES)} local receipt and media round trips, no network")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence-root", type=Path, required=True)
    with patch.dict(os.environ, {"XIAOBAI_BOS_BUCKET": ""}):
        replay_local(parser.parse_args().evidence_root.resolve())
