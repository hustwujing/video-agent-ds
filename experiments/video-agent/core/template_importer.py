"""Zero-config template package importer for arbitrary v1/v2/v5+ blueprints & characters.

Installs external template ZIP archives or unpacked directories strictly into
``experiments/video-agent/library/{blueprints,characters}/`` (never touching
read-only ``templates/`` or ``docs/``), automatically hydrates sibling/ancestor
bundle ``assets/`` directories, and verifies loading, adaptability synthesis,
media resolution, and catalog discoverability.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from core.catalog import LocalCatalogProvider
from core.loader import LIBRARY_ROOT, load_blueprint, load_character_pack
from core.template_upgrader import upgrade_blueprint_to_v3

_RAW_ARCHIVE_ASSET_DIRS = {"canvas", "references", "raw_exports", "psd", "project_backups"}


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """Safely decode non-ASCII filenames from macOS/Windows ZIP archives."""
    raw_name = info.filename
    if info.flag_bits & 0x800:
        return raw_name
    try:
        raw_bytes = raw_name.encode("cp437")
    except UnicodeEncodeError:
        return raw_name
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_name


def _is_junk_entry(rel_path: str) -> bool:
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    for p in parts:
        if p == "__MACOSX" or p == ".DS_Store" or p.startswith("._"):
            return True
    return False


MAX_ZIP_ENTRIES = 5000
MAX_ZIP_TOTAL_BYTES = 500 * 1024 * 1024  # 500 MB cap against zip bombs


def _assert_no_escaping_symlinks(src_dir: Path, boundary_root: Path) -> None:
    """Reject symlinks inside a directory package that escape boundary_root."""
    boundary = boundary_root.resolve()
    for p in src_dir.rglob("*"):
        if p.is_symlink():
            target = p.resolve()
            try:
                target.relative_to(boundary)
            except ValueError as exc:
                raise ValueError(f"Symlink escapes template package boundary: {p} -> {target}") from exc


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Extract ZIP safely with zip-slip, symlink, and zip-bomb protection plus Chinese filename decoding."""
    dest_resolved = dest_dir.resolve()
    entry_count = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            decoded = _decode_zip_filename(info).replace("\\", "/")
            if not decoded or _is_junk_entry(decoded):
                continue
            entry_count += 1
            if entry_count > MAX_ZIP_ENTRIES:
                raise ValueError(f"ZIP exceeds maximum entry limit ({MAX_ZIP_ENTRIES})")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Symlink entry inside ZIP is forbidden: {decoded}")
            rel = Path(decoded)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe zip entry path blocked: {decoded}")
            out_path = (dest_resolved / rel).resolve()
            if dest_resolved not in out_path.parents and out_path != dest_resolved:
                raise ValueError(f"Zip-slip path blocked: {decoded}")
            if info.is_dir() or decoded.endswith("/"):
                out_path.mkdir(parents=True, exist_ok=True)
            else:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, out_path.open("wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_ZIP_TOTAL_BYTES:
                            raise ValueError(f"ZIP exceeds maximum uncompressed size limit ({MAX_ZIP_TOTAL_BYTES // (1024 * 1024)} MB)")
                        dst.write(chunk)


def _collect_referenced_asset_paths(bp_dir: Path) -> set[str]:
    """Scan blueprint JSON files for relative ``assets/...`` references (including non-ASCII/CJK paths)."""
    refs: set[str] = set()
    asset_pat = re.compile(r"assets/[^\s\"'<>\\`|]+")
    for fname in ("manifest.json", "shots.json", "timeline.json", "assets.json", "prompts.json", "beats.json", "world_assets.json"):
        fp = bp_dir / fname
        if not fp.exists():
            continue
        try:
            txt = fp.read_text(encoding="utf-8")
        except Exception:
            continue
        if fname == "assets.json":
            try:
                doc = json.loads(txt)
                # Prefer logical_assets + preview items rather than dumping raw canvas archive listings
                for item in doc.get("logical_assets") or []:
                    p = str(item.get("path") or "").strip()
                    if p.startswith("assets/"):
                        refs.add(p)
                for item in doc.get("assets") or []:
                    p = str(item.get("path") or "").strip()
                    if p.startswith("assets/") and "/previews/" in p:
                        refs.add(p)
                continue
            except Exception:
                pass
        for m in asset_pat.findall(txt):
            cleaned = m.rstrip(".,;\"')]}:,")
            if cleaned and cleaned != "assets/":
                refs.add(cleaned)
    return refs


def _find_bundle_assets_root(bp_dir: Path, extract_root: Path) -> Path | None:
    """Locate an external ``assets/`` directory sibling or ancestor to ``bp_dir``, strictly inside ``extract_root``."""
    bp_resolved = bp_dir.resolve()
    extract_resolved = extract_root.resolve()
    if bp_resolved != extract_resolved:
        cur = bp_resolved.parent
        while cur == extract_resolved or extract_resolved in cur.parents:
            cand = cur / "assets"
            if cand.is_dir() and cand.resolve() != (bp_resolved / "assets").resolve():
                return cand
            if cur == extract_resolved or cur == cur.parent:
                break
            cur = cur.parent
    # Fallback: check one level down from extract_root (e.g. single top-level wrapper folder)
    for child in extract_resolved.iterdir():
        if child.is_dir() and (child / "assets").is_dir():
            cand = child / "assets"
            if cand.resolve() != (bp_resolved / "assets").resolve():
                return cand
    return None


def _copy_referenced_assets(
    bundle_assets_dir: Path,
    dest_assets: Path,
    referenced_paths: set[str],
) -> tuple[int, int]:
    """Copy explicitly referenced asset files with strict path-traversal containment checks."""
    src_root = bundle_assets_dir.resolve()
    dst_root = dest_assets.resolve()
    extra_copied = 0
    extra_bytes = 0
    for rel in sorted(referenced_paths):
        if not rel.startswith("assets/"):
            continue
        sub_rel = rel[len("assets/"):].replace("\\", "/")
        rel_path = Path(sub_rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ValueError(f"Unsafe asset path traversal blocked: {rel}")
        src_file = (src_root / rel_path).resolve()
        dst_file = (dst_root / rel_path).resolve()
        try:
            src_file.relative_to(src_root)
            dst_file.relative_to(dst_root)
        except ValueError as exc:
            raise ValueError(f"Asset path escapes bundle root: {rel}") from exc
        if src_file.is_file() and not dst_file.exists():
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            extra_copied += 1
            extra_bytes += dst_file.stat().st_size
    return extra_copied, extra_bytes


def _copy_runtime_assets(
    bundle_assets_dir: Path,
    dest_bp_dir: Path,
    referenced_paths: set[str],
    include_raw_archives: bool = False,
) -> dict[str, Any]:
    """Copy runtime bundle ``assets/`` into ``dest_bp_dir/assets/`` while skipping bloat archives unless referenced."""
    dest_assets = dest_bp_dir / "assets"
    dest_assets.mkdir(parents=True, exist_ok=True)
    copied_dirs: list[str] = []
    skipped_dirs: list[str] = []
    copied_files = 0
    copied_bytes = 0

    for child in sorted(bundle_assets_dir.iterdir()):
        if child.name.startswith(".") or child.name == "__MACOSX":
            continue
        if child.is_dir():
            if not include_raw_archives and child.name.lower() in _RAW_ARCHIVE_ASSET_DIRS:
                skipped_dirs.append(child.name)
                continue
            target_sub = dest_assets / child.name
            if target_sub.exists():
                shutil.rmtree(target_sub)
            shutil.copytree(child, target_sub, ignore=shutil.ignore_patterns(".DS_Store", "._*", "__MACOSX"))
            copied_dirs.append(child.name)
            for f in target_sub.rglob("*"):
                if f.is_file():
                    copied_files += 1
                    copied_bytes += f.stat().st_size
        elif child.is_file():
            shutil.copy2(child, dest_assets / child.name)
            copied_files += 1
            copied_bytes += child.stat().st_size

    # Guarantee every explicitly referenced asset file is copied safely (with traversal containment)
    extra_copied, extra_bytes = _copy_referenced_assets(bundle_assets_dir, dest_assets, referenced_paths)
    copied_files += extra_copied
    copied_bytes += extra_bytes

    return {
        "bundle_assets_source": str(bundle_assets_dir),
        "copied_subdirs": copied_dirs,
        "skipped_raw_archive_subdirs": skipped_dirs,
        "extra_referenced_files_copied": extra_copied,
        "copied_files": copied_files,
        "copied_mb": round(copied_bytes / (1024 * 1024), 2),
    }


def _safe_dir_name(raw_name: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", raw_name.strip()).strip("_")
    return cleaned or fallback


def import_template_package(
    source_path: str | Path,
    *,
    overwrite: bool = True,
    include_raw_archives: bool = False,
    library_root: Path | None = None,
    auto_upgrade_v3: bool = True,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Import a template package (.zip or directory) into ``library/blueprints`` (and/or ``library/characters``).

    When ``auto_upgrade_v3=True`` (default), any legacy v1/v2/v5 blueprint is automatically upgraded
    once at import time via ``upgrade_blueprint_to_v3()`` into strict native ``template.blueprint/v3``
    and validated against the authoritative v3 schema validator.
    """
    src = Path(source_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Template package not found: {src}")

    lib_root = Path(library_root).resolve() if library_root else LIBRARY_ROOT
    bp_lib_dir = lib_root / "blueprints"
    ch_lib_dir = lib_root / "characters"
    bp_lib_dir.mkdir(parents=True, exist_ok=True)
    ch_lib_dir.mkdir(parents=True, exist_ok=True)

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if src.is_file() and src.suffix.lower() == ".zip":
            tmp_ctx = tempfile.TemporaryDirectory(prefix="updream_tpl_import_")
            work_root = Path(tmp_ctx.name)
            _safe_extract_zip(src, work_root)
        elif src.is_dir():
            work_root = src
        else:
            raise ValueError(f"Unsupported template package (expect .zip or directory): {src}")

        bp_manifests: list[tuple[Path, dict[str, Any]]] = []
        ch_manifests: list[tuple[Path, dict[str, Any]]] = []
        for mp in sorted(work_root.rglob("manifest.json")):
            rel_parts = mp.relative_to(work_root).parts
            if any(part in ("__MACOSX", ".legacy_backup") or part.startswith(".") for part in rel_parts[:-1]):
                continue
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("blueprint_id"):
                bp_manifests.append((mp.parent, data))
            elif data.get("pack_id"):
                ch_manifests.append((mp.parent, data))

        if not bp_manifests and not ch_manifests:
            raise ValueError(f"No valid blueprint or character manifest.json found inside: {src}")

        imported_blueprints: list[dict[str, Any]] = []
        imported_characters: list[dict[str, Any]] = []

        for bp_src_dir, manifest in bp_manifests:
            bid = str(manifest["blueprint_id"]).strip()
            # Flat ZIP archives extract manifest.json directly into random temp work_root -> ALWAYS use bid as dir_name!
            is_flat_temp = (bp_src_dir.resolve() == work_root.resolve() and tmp_ctx is not None) or bp_src_dir.name.startswith("updream_tpl_import_")
            dir_name = _safe_dir_name(bid, "imported_blueprint") if is_flat_temp else _safe_dir_name(bp_src_dir.name, _safe_dir_name(bid, "imported_blueprint"))
            dest_dir = bp_lib_dir / dir_name
            if dest_dir.exists() and not overwrite:
                raise FileExistsError(f"Blueprint directory already exists: {dest_dir}")

            # Stage in temporary sibling dir so failed hydration / v3 validation rolls back atomically
            stage_dir = bp_lib_dir / f".staging_{dir_name}_{uuid.uuid4().hex[:8]}"
            backup_old: Path | None = None
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            try:
                _assert_no_escaping_symlinks(bp_src_dir, work_root)
                shutil.copytree(bp_src_dir, stage_dir, ignore=shutil.ignore_patterns(".DS_Store", "._*", "__MACOSX"))

                # Hydrate external bundle assets/ if present
                asset_report: dict[str, Any] | None = None
                bundle_assets = _find_bundle_assets_root(bp_src_dir, work_root)
                if bundle_assets is not None:
                    _assert_no_escaping_symlinks(bundle_assets, work_root)
                    ref_paths = _collect_referenced_asset_paths(bp_src_dir)
                    asset_report = _copy_runtime_assets(
                        bundle_assets,
                        stage_dir,
                        ref_paths,
                        include_raw_archives=include_raw_archives,
                    )

                # One-time import-time upgrade to strict native template.blueprint/v3
                upgrade_report: dict[str, Any] | None = None
                if auto_upgrade_v3:
                    upgrade_report = upgrade_blueprint_to_v3(stage_dir, use_llm=use_llm)
                    v3_errs = upgrade_report.get("v3_validation_errors") or []
                    if v3_errs:
                        raise ValueError(f"Blueprint '{bid}' failed v3 validation and was rolled back: {v3_errs[:5]}")

                if dest_dir.exists():
                    backup_old = bp_lib_dir / f".old_{dir_name}_{uuid.uuid4().hex[:8]}"
                    shutil.move(str(dest_dir), str(backup_old))
                shutil.move(str(stage_dir), str(dest_dir))
                if backup_old is not None and backup_old.exists():
                    shutil.rmtree(backup_old, ignore_errors=True)
            except Exception:
                if backup_old is not None and backup_old.exists() and not dest_dir.exists():
                    try:
                        shutil.move(str(backup_old), str(dest_dir))
                    except Exception:
                        pass
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise

            # Always verify the newly installed directory directly
            bp = load_blueprint(str(dest_dir))
            shots = bp.get("shots") or []
            clips_ready = sum(1 for s in shots if s.get("clean_clip_local"))
            missing_clips = [s["shot_id"] for s in shots if not s.get("clean_clip_local")]
            audio_tracks = bp.get("reference_assets", {}).get("aligned_audio_tracks", {})
            audio_ready = {k: bool(v.get("local_path")) for k, v in audio_tracks.items()}
            kits = bp.get("reference_assets", {}).get("scene_and_prop_kit", [])
            props_ready = [k.get("asset_code") for k in kits if k.get("asset_type") == "固定配角或道具图" and k.get("local_path")]
            scenes_ready = [k.get("asset_code") for k in kits if k.get("asset_type") == "场景空镜底图" and k.get("local_path")]
            adapt = bp.get("adaptability") or {}

            cat_rank: int | None = None
            if not library_root:
                cat = LocalCatalogProvider()
                hits = cat.search(bp["title"], entity_types=["blueprint"], top_k=5).get("results") or []
                for idx_h, h in enumerate(hits, start=1):
                    if h.get("id") == bid:
                        cat_rank = idx_h
                        break

            imported_blueprints.append(
                {
                    "blueprint_id": bid,
                    "title": bp["title"],
                    "dir_name": dest_dir.name,
                    "installed_dir": str(dest_dir),
                    "schema_version": bp.get("schema_version"),
                    "template_category": bp.get("template_category"),
                    "sound_mode": bp.get("sound_mode"),
                    "default_aspect_ratio": bp.get("default_aspect_ratio"),
                    "variants": {
                        vid: {
                            "title": v.get("title") or v.get("label") or vid,
                            "shot_count": len(v.get("shot_ids") or []),
                        }
                        for vid, v in (bp.get("variants") or {}).items()
                    },
                    "slots": [
                        {
                            "slot_id": sl["slot_id"],
                            "slot_type": sl.get("slot_type"),
                            "layer_kind": sl.get("layer_kind"),
                            "supported_modes": sl.get("supported_modes", []),
                            "role_name": sl.get("role_name"),
                            "default_action": sl.get("default_action"),
                        }
                        for sl in (bp.get("slots") or [])
                    ],
                    "shots_total": len(shots),
                    "shots_with_local_clip": clips_ready,
                    "missing_clips": missing_clips,
                    "audio_tracks_ready": audio_ready,
                    "props_ready": props_ready,
                    "scenes_ready": scenes_ready,
                    "preview_cover_ready": bool(bp.get("reference_assets", {}).get("preview_demo", {}).get("cover_local")),
                    "adaptability": {
                        "schema_version": adapt.get("schema_version"),
                        "is_native_v3": bool(adapt.get("is_native_v3")),
                        "composable_layers": {
                            k: v.get("kind") for k, v in (adapt.get("composable_layers") or {}).items()
                        },
                        "cast_mode_policy_modes": list((adapt.get("cast_mode_policy") or {}).keys()),
                        "supports_dynamic_npc_slots": bool(adapt.get("supports_dynamic_npc_slots")),
                    },
                    "v3_upgrade": upgrade_report,
                    "execution_policies_loaded": sorted((bp.get("execution_policies") or {}).keys()),
                    "catalog_title_search_rank": cat_rank,
                    "external_assets_hydrated": asset_report,
                }
            )

        for ch_src_dir, manifest in ch_manifests:
            pid = str(manifest["pack_id"]).strip()
            is_flat_ch = (ch_src_dir.resolve() == work_root.resolve() and tmp_ctx is not None) or ch_src_dir.name.startswith("updream_tpl_import_")
            dir_name = _safe_dir_name(pid, "imported_character") if is_flat_ch else _safe_dir_name(ch_src_dir.name, _safe_dir_name(pid, "imported_character"))
            dest_dir = ch_lib_dir / dir_name
            if dest_dir.exists() and not overwrite:
                raise FileExistsError(f"Character directory already exists: {dest_dir}")
            stage_ch = ch_lib_dir / f".staging_{dir_name}_{uuid.uuid4().hex[:8]}"
            backup_ch: Path | None = None
            try:
                _assert_no_escaping_symlinks(ch_src_dir, work_root)
                shutil.copytree(ch_src_dir, stage_ch, ignore=shutil.ignore_patterns(".DS_Store", "._*", "__MACOSX"))
                if dest_dir.exists():
                    backup_ch = ch_lib_dir / f".old_{dir_name}_{uuid.uuid4().hex[:8]}"
                    shutil.move(str(dest_dir), str(backup_ch))
                shutil.move(str(stage_ch), str(dest_dir))
                if backup_ch is not None and backup_ch.exists():
                    shutil.rmtree(backup_ch, ignore_errors=True)
            except Exception:
                if backup_ch is not None and backup_ch.exists() and not dest_dir.exists():
                    try:
                        shutil.move(str(backup_ch), str(dest_dir))
                    except Exception:
                        pass
                shutil.rmtree(stage_ch, ignore_errors=True)
                raise
            cinfo: dict[str, Any] = {"pack_id": pid, "installed_dir": str(dest_dir)}
            if not library_root:
                try:
                    cpack = load_character_pack(pid)
                    cinfo["canonical_name"] = cpack.get("canonical_name")
                    cinfo["has_local_media"] = cpack.get("has_local_media")
                except Exception as exc:
                    cinfo["load_warning"] = str(exc)
            imported_characters.append(cinfo)

        return {
            "source_path": str(src),
            "library_root": str(lib_root),
            "imported_blueprints": imported_blueprints,
            "imported_characters": imported_characters,
        }
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
