"""Replace the UpDream upload boundary while keeping real media preprocessing."""

from pathlib import Path
from unittest.mock import patch

from core.media_ops import sha256_file


def mock_asset_upload():
    def upload(path: Path, cache_path: Path, project_id=None, dry_run=False):
        digest = sha256_file(path)
        return {"url": f"https://assets.example/{digest}/{path.name}", "cache_hit": False}

    return patch("core.media_ops.upload_asset_cached", side_effect=upload)
