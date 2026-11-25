"""契约版本号单一来源 + 版线护栏（Issue #2784 S2）。

护栏守护两件事：
1. **对外契约的 info.version 就是单一来源的值**——不再由各进程入口各自
   硬编码（本单修复前仓库同时存在 2.2.0 五处与 2.2.2 两处）；
2. **测试线契约版本对现网合法**——是现网发布快照的合法递进步且为预发布，
   避免再次出现「2.2.0 -> 2.5.0」跳版（跳版号从未上现网，却触发 CLI 升级提醒）。
"""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import contract_versioning as cv
from src.api.main import app

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / "help" / "api" / "openapi-baseline.json"

#: `version="2.3.0a1"` / `"version": "2.3.0a1"` 这类硬编码契约版本字面量；
#: 左词边界避免把 `sdk_version=`、`"mock_version":` 之类的相邻字段误判成契约版本。
_VERSION_LITERAL_RE = re.compile(
    r'(?<![a-zA-Z_])(?:"version"\s*:\s*|version\s*=\s*)"2\.[0-9]+\.[0-9]+[a-z0-9]*"'
)


@pytest.fixture(scope="module")
def contract():
    return TestClient(app).get("/openapi.json").json()


def test_contract_root_version_is_single_source(contract):
    assert contract["info"]["version"] == cv.CONTRACT_VERSION


def test_contract_version_is_legal_prerelease_of_production_snapshot(contract):
    production = json.loads(BASELINE.read_text(encoding="utf-8"))["info"]["version"]
    errors = cv.check_successor(production, contract["info"]["version"])
    assert errors == [], "测试线契约版本必须是从现网版本合法递进的预发布版：" + "; ".join(errors)
    assert cv.is_prerelease(contract["info"]["version"]), (
        "测试线契约必须带 a/b/rc 预发布后缀，否则 CLI 无法区分测试契约与现网契约"
    )


def test_contract_aggregator_shares_the_same_constant():
    from src.api import openapi_merge

    assert openapi_merge.CONTRACT_VERSION == cv.CONTRACT_VERSION


def test_no_contract_version_literal_anywhere_in_api_package():
    """扫全包（含子目录）：进程入口、契约聚合、健康探针等落点都不得复制版本字面量。"""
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


# --------------------------------------------------------------------------
# 文档层护栏：规则与测试契约通道必须写在仓库里，否则下一次 bump 又回到随手改
# --------------------------------------------------------------------------

def test_contributing_documents_version_policy():
    text = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "契约版本号策略" in text, "CONTRIBUTING 必须含「契约版本号策略」章节"
    assert "禁跳版" in text
    assert "contract_versioning" in text, "策略章节必须指向实现位置（单一事实源）"
    assert "x-changelog" in text, "策略章节必须说明变更通知入口"


def test_deploy_readme_pins_the_test_contract_channel():
    text = (REPO_ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
    assert "topxtopx" in text, "部署清单必须写明测试契约通道域名"
    assert "预发布" in text, "部署清单必须写明测试通道承载预发布契约（a/b/rc）"


def test_version_policy_design_note_exists():
    note = REPO_ROOT / "docs" / "issue-2784" / "version-policy.md"
    assert note.is_file(), "版本策略设计说明必须入仓，供后续 bump 时查证判据"
