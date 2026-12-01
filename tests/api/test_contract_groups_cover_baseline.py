"""Issue #5182 A2：四进程合并契约的组集合必须覆盖基线（防「只挂 legacy」回归）。

背景：`runs` 路由曾只挂 legacy 单进程 `src/api/main.py`，而四进程合并契约经
`openapi_merge.compose_contract` 聚合 mgmt + event/worker/insight + legacy 片段。
基线 `contracts/openapi_baseline.json` 由 legacy 全量渲染生成（34 组，含 `runs`），
于是「仅 legacy 存在」的路由族会让合并结果恒缺组、部署后契约恒降级（fail-open 静默）。

本用例走**生产合并口径**（`compose_contract`，非 legacy 全量渲染
`scripts/check-openapi-endpoints.build_current_contract`），断言：
1. 基线 groups ⊆ 合并契约的命令组；
2. 合并 paths 含 `/api/runs/{run_id}`；
3. 负控：把 runs 路径从合并结果剔除后，同一子集断言必须失败——保证漏挂载能被拦住。
"""
from __future__ import annotations

import json
import os

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BASELINE_PATH = os.path.join(_REPO_ROOT, "contracts", "openapi_baseline.json")


def _baseline_groups() -> set:
    with open(_BASELINE_PATH, encoding="utf-8") as f:
        return set(json.load(f).get("groups") or [])


def _missing_groups(merged: dict) -> set:
    from src.api.openapi import contract_command_groups

    return _baseline_groups() - contract_command_groups(merged)


@pytest.fixture(scope="module")
def merged_contract():
    """真实合并契约（mgmt + 三 peer 子进程渲染 + legacy 片段）。约 25s，模块级复用。"""
    from src.api import openapi_merge

    # CI 若带 GRAPE_PROCESS_ROLE=worker/event/insight，compose_contract 会短路成自身 spec；
    # 本门禁必须走 mgmt 合并路径，显式以 mgmt 口径渲染。
    original_role = openapi_merge._ROLE
    openapi_merge._ROLE = "mgmt"
    try:
        from src.api.grape_server import app as mgmt_app

        return openapi_merge.compose_contract(mgmt_app)
    finally:
        openapi_merge._ROLE = original_role


def test_merged_contract_covers_all_baseline_groups(merged_contract):
    missing = _missing_groups(merged_contract)
    assert not missing, (
        f"四进程合并契约缺基线组 {sorted(missing)}——"
        "新增对外路由族只挂 legacy 时，四进程部署会契约降级（Issue #5182）"
    )


def test_merged_contract_contains_runs_status_path(merged_contract):
    assert "/api/runs/{run_id}" in (merged_contract.get("paths") or {}), (
        "合并契约缺 /api/runs/{run_id}——worker 未挂载 runs 或 openapi 合并白名单漏补"
    )


def test_gate_rejects_contract_without_runs_negative_control(merged_contract):
    """负控：剔除 runs 路径后必须判定缺组——证明上面的断言能在漏挂载时变红。"""
    copy = json.loads(json.dumps(merged_contract))
    copy["paths"] = {
        p: ops for p, ops in (copy.get("paths") or {}).items()
        if not p.startswith("/api/runs")
    }
    missing = _missing_groups(copy)
    assert "runs" in missing, (
        "门禁未能识别缺失的 runs 组——防回归用例失效"
    )