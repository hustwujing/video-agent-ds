"""Execute an owner-scoped host process with a Linux Landlock file allowlist."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import stat
import sys
from pathlib import Path

EXPERIMENT = Path(__file__).resolve().parents[1]
OWNER_ID = re.compile(r"[a-f0-9]{32}")
READ = (1 << 0) | (1 << 2)
READ_DIR = 1 << 3
WRITE_FILE = (1 << 1) | (1 << 14)
ALL_FS = (1 << 15) - 1


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def restrict(workspace: Path) -> None:
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("User isolation requires Linux Landlock")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def checked(result: int) -> int:
        if result < 0:
            raise OSError(ctypes.get_errno(), "Could not apply workspace filesystem restrictions")
        return result

    if checked(libc.syscall(444, 0, 0, 1)) < 3:
        raise RuntimeError("User isolation requires Landlock ABI 3 or later")
    access = ctypes.c_uint64(ALL_FS)
    ruleset = checked(libc.syscall(444, ctypes.byref(access), ctypes.sizeof(access), 0))

    def allow(path: Path, permissions: int) -> None:
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                permissions &= READ | WRITE_FILE
            rule = PathRule(permissions, fd)
            checked(libc.syscall(445, ruleset, 1, ctypes.byref(rule), 0))
        finally:
            os.close(fd)

    def material_targets(view: Path) -> list[Path]:
        """Resolve only package roots explicitly linked into this trusted task view."""
        cache = Path(os.environ.get("XIAOBAI_LIBRARY_CACHE_ROOT",
                                    str(Path(os.environ["XIAOBAI_DATA"]) / "material-library"))).resolve()
        targets = []
        for directory, folders, files in os.walk(view, followlinks=False):
            for name in (*folders, *files):
                link = Path(directory) / name
                if not link.is_symlink():
                    continue
                target = link.resolve(strict=True)
                relative = target.relative_to(cache) if target.is_relative_to(cache) else None
                if (relative is None or not target.is_dir() or len(relative.parts) != 4
                        or not re.fullmatch(r"process-\d+-[a-f0-9]{12}", relative.parts[0])
                        or relative.parts[1] != "packages" or not relative.parts[2].isdigit()
                        or not re.fullmatch(r"\d+-[a-f0-9]{64}", relative.parts[3])):
                    raise PermissionError("Material view target is outside the process cache")
                targets.append(target)
        return list(dict.fromkeys(targets))

    try:
        shared_paths = [
            Path(absolute) for absolute in (
                "/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/hosts", "/etc/resolv.conf",
                "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache",
                "/etc/ssl", "/etc/alternatives", "/etc/fonts", "/var/cache/fontconfig",
                "/etc/localtime", "/etc/host.conf", "/etc/machine-id", "/etc/os-release", "/etc/mime.types",
            )
        ]
        shared_paths.extend(EXPERIMENT / name for name in (
            "core", "pi-extension", "prompts", "node_modules", "overlays", "library", "package.json",
        ))
        if os.environ.get('VIDEO_AGENT_TEMPLATES_ROOT'):
            view = Path(os.environ['VIDEO_AGENT_TEMPLATES_ROOT']).resolve(strict=True)
            shared_paths.append(view)
            exact_material_roots=material_targets(view)
            shared_paths.extend(exact_material_roots)
            os.environ['VIDEO_AGENT_ALLOWED_MATERIAL_ROOTS']=os.pathsep.join(map(str,exact_material_roots))
        else:
            shared_paths.append(EXPERIMENT.parents[1] / "templates")
        root = EXPERIMENT.parents[1]
        shared_paths.extend((root / ".venv", root / "shared", root / "edit-worker",
                             Path(os.environ["XIAOBAI_DATA"]) / "bin"))
        # Only this immutable model package is readable, never its model siblings.
        asr_model = Path(os.environ["XIAOBAI_DATA"]) / "models/asr-whisper-large-v3-turbo"
        if asr_model.is_symlink():
            raise PermissionError("ASR model root must not be a symlink")
        shared_paths.append(asr_model)
        allow(root, READ_DIR)
        # Python resolves the core package by listing its parent import directory.
        allow(EXPERIMENT, READ_DIR)
        for path in shared_paths:
            allow(path, READ | READ_DIR)
        if os.environ.get('XIAOBAI_MEDIA_JOB_ID'):
            # Generation CLIs keep their SQL receipt ledger behind the same
            # maintenance exclusion as the host. Grant only this control inode,
            # never its data-directory siblings or application credentials.
            from shared.maintenance import lock_path
            marker=lock_path()
            if marker.is_symlink():raise PermissionError('Database control marker must not be a symlink')
            marker.touch(exist_ok=True)
            allow(marker,(1 << 2) | WRITE_FILE)  # Read/write control data, no execute grant.
        for device in ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"):
            allow(Path(device), READ | WRITE_FILE)
        allow(workspace, ALL_FS)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(446, ruleset, 0))
    finally:
        os.close(ruleset)


def main() -> None:
    owner = os.environ.get("VIDEO_AGENT_OWNER_ID", "")
    if not OWNER_ID.fullmatch(owner) or len(sys.argv) < 2:
        raise SystemExit("Missing workspace identity")
    parent = Path(os.environ["VIDEO_AGENT_WORKSPACES_DIR"]).resolve(strict=True)
    workspace = parent / owner
    if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
        raise SystemExit("Invalid workspace")
    for directory in ("home", "tmp", "runs", "sessions"):
        target = workspace / directory
        target.mkdir(mode=0o700, exist_ok=True)
        if target.resolve(strict=True) != target or not target.is_dir():
            raise SystemExit("Invalid workspace directory")
    os.environ.update(
        HOME=str(workspace / "home"),
        TMPDIR=str(workspace / "tmp"),
        XDG_CONFIG_HOME=str(workspace / "home" / ".config"),
        XDG_CACHE_HOME=str(workspace / "home" / ".cache"),
    )
    restrict(workspace)
    os.execvpe(sys.argv[1], sys.argv[1:], os.environ)


if __name__ == "__main__":
    main()
