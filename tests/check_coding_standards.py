"""Keep the repository engineering contract complete and tied to live code anchors."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
CHAPTERS = [ROOT / "docs" / "standards" / f"{index:02d}-{name}.md" for index, name in enumerate((
    "architecture", "distributed-protocol", "database", "task-queue", "external-effects",
    "configuration-capacity", "errors", "observability", "api-frontend", "storage-materials",
    "security", "testing-release", "media-providers", "credit-settlement",
), 1)]
CHECKLISTS = [ROOT / "docs" / "checklists" / name for name in (
    "code-review.md", "database-change.md", "deployment.md", "task-extension.md",
    "provider-integration.md", "model-probing.md", "credit-integration.md", "credit-fault-recovery.md",
)]


def links(source):
    for target in re.findall(r"\[[^]]+\]\(([^)]+)\)", source.read_text()):
        if "://" not in target and not target.startswith("#"):
            yield (source.parent / target.split("#", 1)[0]).resolve()


def check_recovery(root):
    docs = root / "docs"
    scenarios = {row.split("|")[1].strip() for row in
                 (docs / "SCENARIO_ERROR_CONTRACTS.md").read_text().splitlines()
                 if row.startswith("| S")}
    matrix = docs / "ERROR_RECOVERY_CONTRACTS.md"
    rows = [row for row in matrix.read_text().splitlines() if row.startswith("| R")]
    assert len(rows) >= 12, "Missing recovery dimensions"
    covered = set()
    for index, row in enumerate(rows, 1):
        key, dimension, refs, oracle, runner, status, evidence = (
            value.strip() for value in row.strip("|").split("|")
        )
        assert key == f"R{index:02d}" and dimension, row
        cases = set(refs.split(","))
        assert cases <= scenarios, key
        covered.update(cases)
        assert all(oracle.partition("→")) and evidence, key
        assert Path(runner).name == runner and (root / "tests" / runner).is_file(), key
        assert status in {"待审", "部分", "通过"}, key
        if status == "通过":
            targets = re.findall(r"\[[^]]+\]\(([^)#]+\.md)\)", evidence)
            assert any((docs / target).resolve().is_relative_to(docs.resolve())
                       and (docs / target).is_file() and (docs / target).resolve() != matrix
                       for target in targets), f"{key} missing evidence document"
    assert covered == scenarios, f"Missing recovery mapping: {scenarios - covered}"


def check_credit_recovery():
    matrix = ROOT / "docs" / "checklists" / "credit-fault-recovery.md"
    rows = [row for row in matrix.read_text().splitlines() if re.match(r"^\| C[0-9]", row)]
    assert len(rows) >= 20, "Missing credit fault cases"
    covered = set()
    for index, row in enumerate(rows, 1):
        key, dimensions, fault, expectation = (v.strip() for v in row.strip("|").split("|"))
        assert key == f"C{index:02d}" and dimensions and fault and expectation, row
        covered.update(dimensions.split("、"))
    expected = {row.split("|")[1].strip() for row in
                (ROOT / "docs" / "ERROR_RECOVERY_CONTRACTS.md").read_text().splitlines()
                if row.startswith("| R")}
    assert covered == expected, f"Check credit recovery dimensions: {covered ^ expected}"


def main():
    index = ROOT / "docs" / "CODING_STANDARDS.md"
    # Check the workflow references and ordering. Review evidence is recorded separately.
    workflow = "standards/12-testing-release.md#开发与验收顺序"
    for source in (ROOT / "AGENTS.md", index, ROOT / "docs/checklists/code-review.md"):
        assert workflow in source.read_text(), f"Missing development workflow in {source}"
    stages = index.read_text().split("## 必须遵守的开发顺序", 1)[1].split("\n## ", 1)[0]
    labels = re.findall(r"^\d+\. \*\*(.*?)\*\*", stages, re.M)
    assert labels == ["按规范开发", "完工后全面复审", "真机专项验收", "其余历史回归与报告"], labels
    assert "## 开发与验收顺序" in (ROOT / "docs/standards/12-testing-release.md").read_text()
    # Deployment workspaces may have private .w/AGENTS.md instructions. Those
    # files are not repository service guides and must remain outside this gate.
    scoped_guides = sorted(path for path in ROOT.glob("*/AGENTS.md") if not path.parent.name.startswith('.'))
    documents = [ROOT / "README.md", ROOT / "AGENTS.md", index, *CHAPTERS, *CHECKLISTS, *scoped_guides]
    documents.extend(ROOT / "docs" / name for name in (
        "API_RECEIPTS.md", "ERROR_CONTRACTS.md", "SCENARIO_ERROR_CONTRACTS.md",
        "ERROR_RECOVERY_CONTRACTS.md",
    ))
    probe_index = ROOT / "deploy" / "providers" / "README.md"
    reports = [probe_index.with_name(name) for name in (
        "ark.md", "happywan.md", "pixverse-v7.md", "openai-image.md",
    )]
    documents.extend([probe_index, *reports])
    check_recovery(ROOT)
    missing = [str(path.relative_to(ROOT)) for path in documents if not path.is_file()]
    assert not missing, "Missing engineering contract files: " + ", ".join(missing)
    check_credit_recovery()
    assert probe_index in set(links(index)) and set(reports) <= set(links(probe_index))
    broken = [(str(source.relative_to(ROOT)), str(target)) for source in documents for target in links(source)
              if not target.exists()]
    assert not broken, "Broken relative documentation links: " + repr(broken)
    assert "docs/CODING_STANDARDS.md" in (ROOT / "AGENTS.md").read_text()
    assert "docs/CODING_STANDARDS.md" in (ROOT / "README.md").read_text()
    for guide in scoped_guides:
        targets = set(links(guide))
        assert ROOT / 'AGENTS.md' in targets and index in targets, f"Missing shared contract links: {guide.relative_to(ROOT)}"
    audit_link = "12-testing-release.md#追源数据库审计红线"
    for guide in (index, CHECKLISTS[0], CHECKLISTS[2]):
        assert audit_link in guide.read_text(), f"Missing source database review link: {guide}"
    provider_docs = {ROOT / "docs" / "standards" / "13-media-providers.md",
                     ROOT / "docs" / "checklists" / "provider-integration.md",
                     ROOT / "docs" / "checklists" / "model-probing.md"}
    credit_docs = {ROOT / "docs" / "standards" / "14-credit-settlement.md",
                   ROOT / "docs" / "checklists" / "credit-integration.md",
                   ROOT / "docs" / "checklists" / "credit-fault-recovery.md"}
    for entry in (ROOT / "AGENTS.md", index, ROOT / "docs" / "checklists" / "task-extension.md"):
        missing = (provider_docs | credit_docs) - set(links(entry))
        assert not missing, f"Missing generation or billing contract links in {entry}: {missing}"
    release = (ROOT / "docs" / "standards" / "12-testing-release.md").read_text()
    assert "## 追源数据库审计红线" in release and "database-change.md#追源数据库审计表" in release
    assert "## 追源数据库审计表" in CHECKLISTS[1].read_text()
    body = "\n".join(path.read_text() for path in [index, *CHAPTERS])
    for phrase in ("MySQL 是", "Redis", "Milvus", "SQLite", "无业务意义", "现状债务",
                   "side_effect_state", "同类型服务", "数据盘", "不可变"):
        assert phrase in body, "Engineering contract lost required boundary: " + phrase
    anchors = {
        "shared/runtime_config.py": ("def allocation", "def validate"),
        "shared/db.py": ("def tx", "def event", "def enqueue"),
        "shared/turns.py": ("def claim", "def finish"),
        "shared/media.py": ("def claim", "def finish"),
        "shared/errors.py": ("class Failure", "side_effect_state"),
        "shared/material_indexer.py": ("class Indexer",),
        "shared/material_cache.py": ("cache-state.sqlite",),
        "api/main.py": ("def events", "def message"),
        "frontend/studio.js": ("visibilitychange", "EventSource"),
        "scripts/publish_frontend.py": ("exist_ok=False",),
    }
    for name, symbols in anchors.items():
        text = (ROOT / name).read_text()
        for symbol in symbols:
            assert symbol in text, f"Documented code anchor disappeared: {name}: {symbol}"
    print(f"PASS: {len(CHAPTERS)} engineering chapters, {len(CHECKLISTS)} checklists, {len(scoped_guides)} scoped guides, links and code anchors")


if __name__ == "__main__":
    main()
