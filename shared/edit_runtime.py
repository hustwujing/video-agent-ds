"""Identity of the deployed editing runner and its measured remote capabilities."""
import hashlib

from . import db
from .settings import ROOT

RUNNER_FILES = ("remote_worker.py", "edit_kit.py")
def bundle():
    files = {name: (ROOT / "edit-worker" / name).read_bytes() for name in RUNNER_FILES}
    version = hashlib.sha256(b"\0".join(files.values())).hexdigest()
    return files, version


def profile():
    _, version = bundle()
    with db.tx() as cur:
        cur.execute("SELECT capabilities FROM edit_runtime_profiles WHERE runner=%s AND is_deleted=0 ORDER BY checked_at DESC LIMIT 1",
                    (version,))
        row = cur.fetchone()
    return db.decode(row["capabilities"]) if row else {"source": "aliyun", "verified": False, "runner": version}
