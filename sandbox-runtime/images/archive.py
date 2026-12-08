"""Copy digest-pinned registry images to a portable, shared OCI image layout."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

ACCEPT = "application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json"
ROLES = ("deepseek", "claude", "codex")


def split_reference(value):
    match = re.fullmatch(r"(https?://[^/]+)/([a-z0-9_./-]+)@(sha256:[a-f0-9]{64})", value)
    if match is None:
        raise ValueError("Each image must be a digest-pinned registry reference")
    return match.groups()


def blob_path(root, digest):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Invalid image digest")
    return root / "blobs" / "sha256" / digest.removeprefix("sha256:")


def copy_blob(root, source, descriptor):
    digest, size = descriptor["digest"], descriptor["size"]
    target = blob_path(root, digest)
    if target.is_file() and target.stat().st_size == size:
        with target.open("rb") as data:
            actual = sha256()
            for chunk in iter(lambda: data.read(8 * 1024**2), b""):
                actual.update(chunk)
        if actual.hexdigest() == digest.removeprefix("sha256:"):
            return
    with NamedTemporaryFile(dir=target.parent, delete=False) as output:
        temporary = Path(output.name)
        actual = sha256()
        count = 0
        try:
            with urlopen(source, timeout=40) as data:
                for chunk in iter(lambda: data.read(8 * 1024**2), b""):
                    count += len(chunk)
                    if count > size:
                        raise ValueError("Registry blob exceeds its manifest size")
                    actual.update(chunk)
                    output.write(chunk)
            if count != size or actual.hexdigest() != digest.removeprefix("sha256:"):
                raise ValueError("Registry blob failed OCI digest or size verification")
            output.flush()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    for name in ROLES:
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    root = args.destination
    (root / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
    index = {"schemaVersion": 2, "manifests": []}
    sources = {}
    for harness in ROLES:
        origin, path, digest = split_reference(getattr(args, harness))
        base = f"{origin}/v2/{path}"
        request = Request(f"{base}/manifests/{digest}", headers={"Accept": ACCEPT})
        with urlopen(request, timeout=20) as data:
            manifest_bytes = data.read(1024 * 1024 + 1)
        if len(manifest_bytes) > 1024 * 1024 or "sha256:" + sha256(manifest_bytes).hexdigest() != digest:
            raise ValueError("Invalid image manifest digest")
        manifest = json.loads(manifest_bytes)
        blob_path(root, digest).write_bytes(manifest_bytes)
        index["manifests"].append({
            "mediaType": manifest["mediaType"], "digest": digest, "size": len(manifest_bytes),
            "annotations": {"org.opencontainers.image.ref.name": f"xiaobai-media-{harness}:v1"},
        })
        for item in [manifest["config"], *manifest["layers"]]:
            sources.setdefault(item["digest"], (f"{base}/blobs/{item['digest']}", item))

    def copy(spec):
        url, descriptor = spec
        copy_blob(root, url, descriptor)

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(copy, sources.values()))
    for name, contents in (("oci-layout", {"imageLayoutVersion": "1.0.0"}), ("index.json", index)):
        temporary = root / (name + ".next")
        temporary.write_text(json.dumps(contents, indent=2) + "\n")
        temporary.replace(root / name)
    print(f"Verified {len(index['manifests'])} images and {len(sources)} unique blobs in {root}")


if __name__ == "__main__":
    main()
