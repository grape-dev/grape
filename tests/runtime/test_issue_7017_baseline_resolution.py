"""Issue #7017：派发基线三元一致性解析（正常 / 冲突 / #7005 / #6874）。

同一解析入口按显式优先级（需求目标交付分支 > 场景基线 > target_base_ref >
仓库默认）给出确定性基线，冲突时保留三角原值并标注；未声明与 sha 不可解析
分别输出可区分 reason，禁止静默择一/静默回落。
"""
from __future__ import annotations

import pytest

RK = "gitcode:owner/repo"
SHA = "a" * 40


# ---------------------------------------------------------------- 纯解析入口


def test_aligned_when_triad_point_to_same_branch():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    out = resolve_dispatch_baseline(
        delivery_ref="weekly-mys", work_branch="weekly-mys",
        target_base_ref="weekly-mys", resolved_sha=SHA, sha_source="api:branch_tip")

    assert out["target_base_ref"] == "weekly-mys"
    assert out["target_base_sha"] == SHA
    assert out["target_base_sha_unresolved"] is False
    assert out["baseline_reason"] == "baseline_aligned"
    assert out["baseline_conflict"] is False


def test_conflict_resolves_by_priority_and_keeps_three_values():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    # 反馈现场：注入 main / target_base_ref ldw / 需求目标 dev-zrr。
    out = resolve_dispatch_baseline(
        delivery_ref="dev-zrr", work_branch="main", target_base_ref="ldw",
        resolved_sha=SHA)

    assert out["target_base_ref"] == "dev-zrr"
    assert out["baseline_source"] == "delivery_target"
    assert out["baseline_reason"] == "baseline_conflict"
    assert out["baseline_conflict"] is True
    assert out["baseline_values"] == {
        "delivery_ref": "dev-zrr", "work_branch": "main",
        "target_base_ref": "ldw"}
    assert "delivery_target>scene_work_branch>target_base_ref" in out["baseline_priority"]


def test_undeclared_is_explicit_not_silent_fallback_7005():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    out = resolve_dispatch_baseline(repo_default="weekly-mys")

    # 场景未声明、未注入、无快照 → 只标注使用仓库默认，不假装已声明。
    assert out["target_base_ref"] == "weekly-mys"
    assert out["baseline_source"] == "repo_default"
    assert out["baseline_reason"] == "baseline_undeclared"
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"]


def test_declared_baseline_without_sha_is_sha_unresolved_6874():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    out = resolve_dispatch_baseline(
        delivery_ref="weekly-mys", work_branch="weekly-mys")

    assert out["target_base_ref"] == "weekly-mys"
    assert out["baseline_reason"] == "base_sha_unresolved"
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"]


# ---------------------------------------------------------------- 派发链路


def test_dispatch_marks_conflict_and_uses_scene_baseline(monkeypatch):
    from src.domains.runtime import a2a_dispatch
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        a2a_dispatch, "_scene_work_branch_for_dispatch",
        lambda repo_key, payload, persisted, evt: "weekly-mys")
    monkeypatch.setattr(
        a2a_dispatch, "_injected_work_branch",
        lambda payload, persisted, evt: "main")
    monkeypatch.setattr(
        repogit, "resolve_branch_tip_sha",
        lambda repo_key, branch, token="": {
            "sha": SHA, "ref": branch, "source": "api:branch_tip", "error": ""})

    payload = {"issue_number": "7017", "target_base_ref": "ldw",
               "context": "建 PR 派发"}
    evt = {"payload": payload}
    fields = a2a_dispatch.apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    assert fields["target_base_ref"] == "weekly-mys"
    assert fields["target_base_sha"] == SHA
    assert fields["baseline_reason"] == "baseline_conflict"
    assert fields["baseline_conflict"] is True
    assert fields["baseline_values"]["target_base_ref"] == "ldw"
    assert fields["baseline_values"]["work_branch"] == "main"


def test_env_contract_converges_and_annotates_conflict(monkeypatch):
    import json

    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.domains.runtime.engine.repogit as repogit

    monkeypatch.setattr(
        repogit, "_read_scene_work_branch",
        lambda repo_key, issue_id="", scene_id="": "weekly-mys")
    env = {"GRAPE_WORK_BRANCH": "main", "GRAPE_TARGET_BASE_REF": "ldw",
           "GRAPE_TARGET_BASE_SHA": SHA}
    ep._inject_baseline_resolution_env(
        env, {"seq": 1}, RK, "7017", "coding", where="test")

    assert env["GRAPE_WORK_BRANCH"] == "weekly-mys"
    assert env["GRAPE_BASELINE_REASON"] == "baseline_conflict"
    assert env["GRAPE_BASELINE_CONFLICT"] == "1"
    assert env["GRAPE_BASELINE_RESOLVED_REF"] == "weekly-mys"
    values = json.loads(env["GRAPE_BASELINE_VALUES"])
    assert values["delivery_ref"] == "weekly-mys"
    assert values["work_branch"] == "main"
    assert values["target_base_ref"] == "ldw"


def test_conflict_without_sha_keeps_conflict_signature():
    from src.kernel.baseline_resolution import resolve_dispatch_baseline

    # 冲突叠加 sha 不可解析：冲突签名优先，sha 缺失由 unresolved 单独表达。
    out = resolve_dispatch_baseline(
        delivery_ref="dev-zrr", work_branch="main", target_base_ref="ldw")

    assert out["target_base_ref"] == "dev-zrr"
    assert out["baseline_reason"] == "baseline_conflict"
    assert out["baseline_conflict"] is True
    assert out["target_base_sha_unresolved"] is True
    assert out["target_base_sha_error"]


def test_env_contract_clears_missing_flags_when_baseline_resolves(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    import src.domains.runtime.engine.repogit as repogit

    # 场景未声明：_inject_work_branch_env 先留 MISSING，三元解析用 target_base_ref
    # 收敛出基线，缺失/故障标记必须随写入同点清掉。
    monkeypatch.setattr(
        repogit, "_read_scene_work_branch",
        lambda repo_key, issue_id="", scene_id="": "")
    env = {"GRAPE_WORK_BRANCH_MISSING": "1", "GRAPE_TARGET_BASE_REF": "weekly-mys",
           "GRAPE_TARGET_BASE_SHA": SHA}
    ep._inject_baseline_resolution_env(
        env, {"seq": 1}, RK, "7017", "coding", where="test")

    assert env["GRAPE_WORK_BRANCH"] == "weekly-mys"
    assert env["GRAPE_BASELINE_REASON"] == "baseline_aligned"
    assert "GRAPE_WORK_BRANCH_MISSING" not in env
    assert "GRAPE_WORK_BRANCH_RESOLVE_FAILED" not in env


def test_a2a_build_pr_card_without_triad_annotates_undeclared(monkeypatch):
    from src.domains.runtime import a2a_dispatch

    monkeypatch.setattr(
        a2a_dispatch, "_scene_work_branch_for_dispatch",
        lambda repo_key, payload, persisted, evt: "")
    monkeypatch.setattr(
        a2a_dispatch, "_injected_work_branch",
        lambda payload, persisted, evt: "")
    monkeypatch.setattr(
        a2a_dispatch, "_target_branch_for_base_sha", lambda *a, **k: "")

    payload = {"context": "建 PR 派发", "target_base_ref": ""}
    evt = {"payload": payload}
    fields = a2a_dispatch.apply_a2a_sha_authority(RK, 0, "coding", evt, payload)

    # 跳过 sha 解析，但 #7005 未声明签名仍要落卡片供下游判断。
    assert fields == {}
    assert payload["baseline_reason"] == "baseline_undeclared"
    assert payload["baseline_conflict"] is False
    assert evt["payload"]["baseline_reason"] == "baseline_undeclared"
