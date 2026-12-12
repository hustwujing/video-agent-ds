"""Exact material package links remain readable without widening Landlock access."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from shared.business import _run_cli
from shared.errors import Failure, OperationError

ROOT = Path(__file__).resolve().parents[1]
BUSINESS = ROOT / "experiments" / "video-agent"
sys.path.insert(0, str(ROOT / "dsh-worker"))
from tools import Tools


class MaterialViewLandlock(unittest.TestCase):
    def launch(self, root, view, package, *, escaped=False):
        owner = "a" * 32
        workspace = root / owner
        workspace.mkdir()
        target = root / "outside" if escaped else package
        target.mkdir()
        (target / "policy.json").write_text('{"readable":true}')
        private = root / "cache" / "process-2-bbbbbbbbbbbb" / "packages" / "2" / ("1-" + "b" * 64)
        private.mkdir(parents=True, exist_ok=True); (private / "private.json").write_text('{}')
        (view / "platform").symlink_to(target)
        code = (
            "from pathlib import Path; import os; from core.loader import allowed_local_media_path,_resolve_local_file; from core.remote_edit import remote_context; "
            "material=Path(os.environ['VIDEO_AGENT_TEMPLATES_ROOT'])/'platform'; "
            "workspace=Path(os.environ['VIDEO_AGENT_WORKSPACES_DIR'])/os.environ['VIDEO_AGENT_OWNER_ID']; "
            "print((material/'policy.json').read_text()); "
            "assert allowed_local_media_path(material/'policy.json'); "
            "assert _resolve_local_file(Path(os.environ['VIDEO_AGENT_TEMPLATES_ROOT']),'platform/policy.json'); "
            "mapped,files=remote_context({'uploads':[],'audit_refs':[['material',str(material/'policy.json')]],'active_shots':[]},None,set()); "
            "assert len(mapped['audit_refs'])==1 and len(files)==1; "
            "assert not allowed_local_media_path(Path(os.environ['XIAOBAI_LIBRARY_CACHE_ROOT'])/'process-2-bbbbbbbbbbbb/packages/2/" + ("1-" + "b" * 64) + "/private.json'); "
            "(workspace/'writable.txt').write_text('ok'); "
            "\ntry:(material/'forbidden.txt').write_text('bad')\n"
            "except PermissionError:print('MATERIAL_READ_ONLY')\n"
            "else:raise SystemExit('material package became writable')"
        )
        env = {
            **os.environ,
            "VIDEO_AGENT_OWNER_ID": owner,
            "VIDEO_AGENT_WORKSPACES_DIR": str(root),
            "VIDEO_AGENT_TEMPLATES_ROOT": str(view),
            "XIAOBAI_DATA": str(root / "data"),
            "XIAOBAI_LIBRARY_CACHE_ROOT": str(root / "cache"),
            "PYTHONPATH": os.pathsep.join((str(BUSINESS), str(ROOT), str(ROOT / "edit-worker"))),
        }
        return subprocess.run(
            [sys.executable, "-m", "core.owner_exec", "/usr/bin/python3", "-c", code],
            cwd=BUSINESS, env=env, capture_output=True, text=True,
        )

    def test_exact_link_target_is_readable_but_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root / "data").mkdir(); cache = root / "cache"; cache.mkdir()
            view = root / "view"; view.mkdir()
            package = cache / "process-1-aaaaaaaaaaaa" / "packages" / "1" / ("1-" + "a" * 64); package.parent.mkdir(parents=True)
            allowed = self.launch(root, view, package)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertIn('readable', allowed.stdout)
            self.assertIn('MATERIAL_READ_ONLY', allowed.stdout)
            self.assertEqual((root / ("a" * 32) / "writable.txt").read_text(), "ok")
            self.assertFalse((package / "forbidden.txt").exists())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root / "data").mkdir(); (root / "cache").mkdir(); view = root / "view"; view.mkdir()
            package = root / "cache" / "unused"
            rejected = self.launch(root, view, package, escaped=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("outside the process cache", rejected.stderr)

    def test_permission_error_is_public_and_non_retryable(self):
        result = types.SimpleNamespace(
            returncode=1,
            stdout=json.dumps({"ok": False, "error": {"type": "PermissionError", "message": "[Errno 13] /private/path"}}).encode(),
            stderr=b"",
        )
        with tempfile.TemporaryDirectory() as folder, patch("shared.business.process.run", return_value=result):
            with self.assertRaises(OperationError) as raised:
                _run_cli(["plan-init", "--topic", "probe"], Path(folder))
        self.assertEqual(raised.exception.failure.code, "material_view_access_denied")
        self.assertFalse(raised.exception.failure.retryable)
        self.assertNotIn("private", raised.exception.failure.message)

    def test_same_turn_blocks_second_deterministic_failure(self):
        tools = Tools(
            {"id": "c" * 32, "lease": "l" * 32},
            {"id": "t" * 32}, Path("/unused"),
        )
        failure = OperationError(Failure(
            "material_view_access_denied", "当前素材暂时无法用于建立方案", "material_access",
        ))
        tools._call = Mock(side_effect=failure)
        with self.assertRaises(OperationError):tools.call("plan_init", {"topic": "first"})
        with self.assertRaises(OperationError) as blocked:tools.call("plan_init", {"topic": "second"})
        self.assertEqual(blocked.exception.failure.code, "material_view_access_denied")
        self.assertIn("请勿重复调用", blocked.exception.failure.guidance)
        tools._call.assert_called_once()


if __name__ == "__main__":
    unittest.main()
