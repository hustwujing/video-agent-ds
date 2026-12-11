"""Offline, lossless cutover of the material library and conversations to shooting V3.

The database snapshot is created before any authoritative row changes. Existing
item keys, owners, timestamps and immutable historical versions are retained.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from shared import db, maintenance, materials
from shared.settings import DATA, ROOT


RULESET = "ai-tool@744439a9693f28f090b7d88bc9bbdfa88a6d4bc3"


def install_distributed_schema():
    maintenance.require_offline()
    with db.connect(autocommit=True) as connection,connection.cursor() as cur:
        statements=(ROOT/'shared/schema.sql').read_text().split(';')
        candidate=next(statement for statement in statements if 'CREATE TABLE IF NOT EXISTS reference_candidates' in statement)
        cur.execute(candidate)


def source_entries(source: Path):
    for group in ("characters", "blueprints"):
        parent = source / group
        for folder in sorted(parent.iterdir() if parent.is_dir() else []):
            if (folder / "manifest.json").is_file():
                yield folder, None, folder.name
    for slug in materials.RUNTIME_SHARED_SLUGS:
        folder = source / slug
        if folder.is_dir():
            yield folder, "shared", slug


def load_current():
    with db.tx() as cur:
        cur.execute("SELECT id,item_key,kind,slug,entity_id,owner_id,ctime,current_version FROM material_items WHERE is_deleted=0 ORDER BY id")
        identity = cur.fetchall()
        pairs = [(row["id"], row["current_version"]) for row in identity]
        descriptors = {}
        for start in range(0, len(pairs), 100):
            page = pairs[start:start + 100]
            marks = ",".join(["(%s,%s)"] * len(page))
            cur.execute("SELECT item_id,item_version,descriptor FROM material_item_versions WHERE (item_id,item_version) IN (" +
                        marks + ") AND is_deleted=0", [value for pair in page for value in pair])
            descriptors.update({row["item_id"]: db.decode(row["descriptor"]) for row in cur.fetchall()})
    if len(identity) != len(descriptors):
        raise RuntimeError("当前素材存在缺失的精确版本，拒绝迁移")
    return identity, descriptors


def package_source(source: Path, temporary: Path):
    rows = {}
    entries = list(source_entries(source))
    for index, (folder, kind, slug) in enumerate(entries, 1):
        archive = temporary / f"source-{index}.zip"
        descriptor = materials.package_folder(folder, archive, kind=kind, slug=slug)
        descriptor = materials.upload_files(descriptor, archive, folder)
        key = (descriptor["kind"], descriptor["slug"])
        if key in rows:
            raise RuntimeError("V3 源素材标识重复：" + repr(key))
        rows[key] = descriptor
        print(f"prepare {index}/{len(entries)} {key[0]}:{key[1]}", flush=True)
    return rows


def upgrade_legacy_blueprint(row, descriptor, source: Path, temporary: Path):
    archive = temporary / ("legacy-" + row["slug"] + ".zip")
    materials.store().get(descriptor["package_ref"], archive)
    unpacked = temporary / ("legacy-" + row["slug"])
    unpacked.mkdir()
    materials.unpack(archive, unpacked)
    folder = unpacked / "files"
    if not folder.is_dir():
        raise RuntimeError("旧素材包缺少 files 目录：" + row["slug"])
    os.environ["VIDEO_AGENT_TEMPLATES_ROOT"] = str(source)
    business = ROOT / "experiments" / "video-agent"
    if str(business) not in sys.path:
        sys.path.insert(0, str(business))
    from core.template_upgrader import upgrade_blueprint_to_v3
    outcome = upgrade_blueprint_to_v3(folder, use_llm=False, force=True)
    if not outcome.get("upgraded") or outcome.get("v3_validation_errors"):
        raise RuntimeError("旧蓝图无法升级为 V3：" + row["slug"] + " " + json.dumps(outcome, ensure_ascii=False))
    packed = temporary / ("upgraded-" + row["slug"] + ".zip")
    upgraded = materials.package_folder(folder, packed, slug=row["slug"])
    return materials.upload_files(upgraded, packed, folder)


def prepare(source: Path, temporary: Path, identity, current):
    prepared = package_source(source, temporary)
    by_key = {(row["kind"], row["slug"]): row for row in identity}
    for row in identity:
        key = (row["kind"], row["slug"])
        if key in prepared:
            continue
        descriptor = current[row["id"]]
        if row["kind"] == "blueprint":
            prepared[key] = upgrade_legacy_blueprint(row, descriptor, source, temporary)
        else:
            # Character/squad remains template.character/v2. Re-publishing the
            # exact immutable package creates a new descriptor/search projection
            # with V3 shooting and voice capabilities without copying the object.
            refreshed = dict(descriptor)
            refreshed["search_documents"] = materials.search_documents(refreshed)
            prepared[key] = refreshed
    missing = sorted(set(by_key) - set(prepared))
    if missing:
        raise RuntimeError("迁移计划遗漏当前素材：" + repr(missing[:10]))
    return prepared


def assert_quiescent(cur):
    for table in ("turns", "media_jobs"):
        cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE status IN ('queued','running') AND is_deleted=0")
        count = cur.fetchone()["n"]
        if count:
            raise RuntimeError(f"{table} 仍有 {count} 个活动任务，拒绝切换")
    cur.execute("SELECT COUNT(*) AS n FROM material_task_refs WHERE active=1 AND is_deleted=0")
    if cur.fetchone()["n"]:
        raise RuntimeError("仍有活动素材任务引用，先完成引用对账再切换")


def reset_runtime_protocol(cur):
    released_refs = 0; after = 0
    while True:
        cur.execute("SELECT id,item_id,item_version FROM conversation_material_refs "
                    "WHERE is_deleted=0 AND id>%s ORDER BY id LIMIT 500 FOR UPDATE", (after,))
        page = cur.fetchall()
        if not page:
            break
        after = page[-1]["id"]
        materials._increment_usage(cur, [(row["item_id"], row["item_version"]) for row in page], retained=-1)
        marks = ",".join(["%s"] * len(page))
        cur.execute("UPDATE conversation_material_refs SET is_deleted=1,mtime=NOW(6) WHERE id IN (" + marks + ")",
                    [row["id"] for row in page])
        if cur.rowcount != len(page):
            raise RuntimeError("对话素材引用在停服迁移中发生变化")
        released_refs += len(page)
    cur.execute("UPDATE approvals SET status='invalidated',mtime=NOW(6) WHERE status IN ('pending','approved') AND is_deleted=0")
    invalidated = cur.rowcount
    cur.execute("UPDATE conversations SET checkpoint=NULL,active_run=NULL,library_revision=NULL,lease=NULL,lease_until=NULL,"
                "director_turn_id=NULL,director_cancel_requested=NULL,mtime=NOW(6) WHERE is_deleted=0")
    reset_conversations = cur.rowcount
    return {"released_conversation_refs": released_refs, "invalidated_approvals": invalidated,
            "reset_conversations": reset_conversations}


def publish(prepared, identity):
    before = {(row["kind"], row["slug"]): {key: row[key] for key in
              ("id", "item_key", "owner_id", "ctime", "current_version")} for row in identity}
    with db.tx() as cur:
        assert_quiescent(cur)
        revision = materials.lock_state(cur) + 1
        order = {"character": 0, "squad": 1, "shared": 2, "blueprint": 3}
        for key in sorted(prepared, key=lambda entry: (order[entry[0]], entry[1])):
            materials.publish_item(prepared[key], None, bootstrap=True, cur=cur, revision=revision)
        materials.record_release(cur, revision)
        reset = reset_runtime_protocol(cur)
    with db.tx() as cur:
        cur.execute("SELECT id,item_key,kind,slug,owner_id,ctime,current_version,metadata FROM material_items WHERE is_deleted=0 ORDER BY id")
        after = cur.fetchall()
        cur.execute("SELECT current_revision,item_count,kind_counts,search_document_count FROM material_release_state WHERE scope_key='global' AND is_deleted=0")
        state = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS n FROM material_items WHERE kind='blueprint' AND is_deleted=0 AND JSON_UNQUOTE(JSON_EXTRACT(metadata,'$.schema_version'))<>'template.blueprint/v3'")
        legacy_blueprints = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n FROM material_task_refs WHERE active=1 AND is_deleted=0")
        active_refs = cur.fetchone()["n"]
    if legacy_blueprints or active_refs:
        raise RuntimeError("V3 切换后不变量校验失败")
    after_by_key = {(row["kind"], row["slug"]): row for row in after}
    for key, old in before.items():
        new = after_by_key.get(key)
        if not new or any(new[field] != old[field] for field in ("id", "item_key", "owner_id", "ctime")):
            raise RuntimeError("素材身份、归属或创建时间未被保留：" + repr(key))
        if new["current_version"] != old["current_version"] + 1:
            raise RuntimeError("现有素材未精确增加一个版本：" + repr(key))
    return {"revision": revision, "items": len(after), "counts": dict(Counter(row["kind"] for row in after)),
            "search_document_count": state["search_document_count"], **reset}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve(); backup = args.backup_dir.resolve()
    if not (source / "blueprints").is_dir() or not (source / "characters").is_dir():
        raise SystemExit("--source 必须是完整 V3 templates 根目录")
    with maintenance.offline():
        manifest = maintenance.snapshot(backup / "database")
        # Fail on missing DDL authority before packaging and uploading hundreds
        # of MiB of immutable candidates. The snapshot still precedes all schema
        # and authoritative row changes.
        install_distributed_schema()
        identity, current = load_current()
        with tempfile.TemporaryDirectory(dir=DATA / "tmp") as temp:
            prepared = prepare(source, Path(temp), identity, current)
            plan = {"ruleset": RULESET, "source": str(source), "source_items": len(list(source_entries(source))),
                    "current_items": len(identity), "published_items": len(prepared),
                    "kinds": dict(Counter(kind for kind, _ in prepared)),
                    "database_backup_sha256": manifest["file_sha256"]}
            backup.mkdir(parents=True, exist_ok=True)
            (backup / "shooting-v3-plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2, default=str))
            result = publish(prepared, identity)
        report = {**plan, **result}
        (backup / "shooting-v3-result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
