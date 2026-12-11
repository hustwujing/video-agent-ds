"""Strict, reusable validation for material packages using the source V3 rules."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from threading import Lock


_lock = Lock()
_validator = None


def _load_validator():
    global _validator
    if _validator is not None:
        return _validator
    with _lock:
        if _validator is not None:
            return _validator
        root = Path(__file__).resolve().parents[1]
        scripts = root / "templates" / "scripts"
        path = scripts / "validate_templates.py"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        spec = importlib.util.spec_from_file_location("xiaobai_template_v3_validator", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("无法加载 V3 素材校验器")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _validator = module.validate_single_blueprint
        return _validator


def validate_blueprint(folder: Path) -> list[str]:
    """Validate one package with the same strict contract used by ai-tool."""
    try:
        return list(_load_validator()(folder, strict_prompt_placeholders=True))
    except (KeyError, TypeError, ValueError, OSError) as error:
        return [f"V3 包结构无法读取：{error}"]
