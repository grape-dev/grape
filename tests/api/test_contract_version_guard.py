
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import contract_versioning as cv
from src.api.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "help" / "api" / "openapi-baseline.json"

_VERSION_LITERAL_RE = re.compile(
    r'(?<![a-zA-Z_])(?:"version"\s*:\s*|version\s*=\s*)"2\.[0-9]+\.[0-9]+[a-z0-9]*"'
)


@pytest.fixture(scope="module")
def contract():
    return TestClient(app).get("/openapi.json").json()


def test_contract_root_version_is_single_source(contract):
    assert contract["info"]["version"] == cv.CONTRACT_VERSION


def _released_snapshots() -> list[dict]:
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in (REPO_ROOT / "contracts" / "released").glob("*.json")
    ]


def _latest_released_snapshot() -> dict:
    snapshots = _released_snapshots()
    assert snapshots, "contracts/released/ 至少要有一次发布冻结快照（现网版本来源）"
    return max(snapshots, key=lambda s: s["release_index"])


def test_contract_version_is_legal_prerelease_of_production_snapshot(contract):
    production = _latest_released_snapshot()["version"]
    if contract["info"]["version"] == production:
        _snap = _latest_released_snapshot()
        _snap_paths = _snap.get("paths") or {}
        _cur_paths = contract.get("paths") or {}
        _changed = [op for op, methods in _cur_paths.items()
                    if (methods or {}).keys() != (_snap_paths.get(op) or {}).keys()
                    or op not in _snap_paths]
        _removed = [op for op in _snap_paths if op not in _cur_paths]
        assert not _changed and not _removed, (
            "契约号等于发布快照但端点面已漂移——语义变更必须递进（如 2.3.1a1）并冻结新快照："
            f"changed={_changed[:5]} removed={_removed[:5]}")
        return
    errors = cv.check_successor(production, contract["info"]["version"])
    assert errors == [], "测试线契约版本必须是从现网版本合法递进的预发布版：" + "; ".join(errors)
    assert cv.is_prerelease(contract["info"]["version"]), (
        "测试线契约必须带 a/b/rc 预发布后缀，否则 CLI 无法区分测试契约与现网契约"
    )


def test_contract_aggregator_shares_the_same_constant():
    from src.api import openapi_merge

    assert openapi_merge.CONTRACT_VERSION == cv.CONTRACT_VERSION


def test_no_contract_version_literal_anywhere_in_api_package():
    offenders = []
    api_root = REPO_ROOT / "src" / "api"
    for path in sorted(api_root.rglob("*.py")):
        hits = _VERSION_LITERAL_RE.findall(path.read_text(encoding="utf-8"))
        if hits:
            offenders.append(f"{path.relative_to(api_root)}: {hits}")
    assert offenders == [], (
        "契约版本号必须取自 src/api/contract_versioning.CONTRACT_VERSION，"
        "不得在入口/聚合/健康探针等落点硬编码：" + "; ".join(offenders)
    )



def test_contributing_documents_version_policy():
    text = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "Contract Version Policy" in text, "CONTRIBUTING 必须含「Contract Version Policy」章节"
    assert "No version skipping" in text
    assert "contract_versioning" in text, "策略章节必须指向实现位置（单一事实源）"
    assert "x-changelog" in text, "策略章节必须说明变更通知入口"


def test_deploy_readme_pins_the_test_contract_channel():
    text = (REPO_ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "测试契约通道" in text, "部署清单必须写明测试契约通道"
    assert "预发布" in text, "部署清单必须写明测试通道承载预发布契约（a/b/rc）"


def test_version_policy_design_note_exists():
    text = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "### 9.4 Contract Version Policy" in text, "版本策略正文必须落在 CONTRIBUTING.md §9.4"
    assert "CONTRACT_VERSION" in text, "策略正文必须指向单一事实源实现"



def test_released_snapshots_are_formal_versions_and_monotone():
    snapshots = _released_snapshots()
    assert snapshots, "contracts/released/ 至少要有一次发布冻结快照（现网版本来源）"
    for s in snapshots:
        assert not cv.is_prerelease(s["version"]), (
            f"发布冻结快照 {s.get('version')} 带预发布后缀——现网只装正式版，"
            f"预发布请走 CONTRACT_VERSION（测试线），冻结只在转正后做"
        )
        assert s.get("paths"), f"发布冻结快照 {s.get('version')} 缺 paths"
    indexes = [s["release_index"] for s in sorted(snapshots, key=lambda s: s["release_index"])]
    assert indexes == sorted(set(indexes)), (
        f"release_index 必须唯一且单调递增，实际={indexes}"
    )
