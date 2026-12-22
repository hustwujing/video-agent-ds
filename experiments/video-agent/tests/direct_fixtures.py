"""Offline fixtures shared with the host direct-adapter, plan and take tests."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
for path in (ROOT, ROOT / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from test_direct_media_adapters import adapter, fake, intents
from test_direct_story import build, state
from test_direct_takes import fixture, update
