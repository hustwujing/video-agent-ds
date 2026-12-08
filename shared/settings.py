import os
from pathlib import Path
from .runtime_config import value

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.getenv("XIAOBAI_DATA", str(ROOT / ".data")))
BUSINESS = ROOT / "experiments/video-agent"
PROMPT = BUSINESS / "prompts/director.md"
MAX_INPUT_FILES = value("MAX_INPUT_FILES")


def setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing {name}")
    return value
