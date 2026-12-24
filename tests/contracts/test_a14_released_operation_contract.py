"""A14：已发布契约（contracts/released/2.3.0.json）的兼容性看护（2026-12-23）。

评审 A14 的三类已发布 operation，本文件把它们钉成可执行断言（只读契约制品 /
OpenAPI / 共享提交流程，不触库）：

1. ``settings_sandbox_provider_scan_templates`` / ``settings_sandbox_template_check``
   —— 已发布语义 = HTTP 200 + 既有字段。异步化只能是 additive；**不得 202**；
   无在线 Worker 不得 409（软提交返回 queued）；**409 仅保留给能力不匹配**
   （``NO_MATCHING_CAPABILITY``，稳定 error_code，不可执行，不重试）。
2. ``devbox_credentials_auto_create`` —— 已发布 200（不 202）；
   ``templates_detected`` 保留且 OpenAPI 类型仍是 integer（值 0），标 deprecated。
3. ``runtime_task_cancel`` / ``runtime_task_converge_event`` —— 跨账号与不存在同形
   404 + ``detail="not found"``，不泄露存在性、归属拒绝前零触碰。

管理台内部入口（``/api/admin/...``）保留 409/202，属于另一层契约，不在此文件断言。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_RELEASED = _REPO / "contracts" / "released" / "2.3.0.json"

#: 2.3.0 冻结快照里登记过的 operationId -> (method, path)。
_IN_2_3_0 = {
    "settings_sandbox_provider_scan_templates":
        ("post", "/api/settings/sandbox-providers/{provider_id}/scan-templates"),
    "settings_sandbox_template_check":
        ("post", "/api/settings/sandbox-templates/{tpl_id}/check"),
    "runtime_task_cancel":
        ("post", "/api/runtime/tasks/{task_id}/cancel"),
    "runtime_task_converge_event":
        ("post", "/api/runtime/tasks/{task_id}/converge-event"),
}

#: A14 三类端点（含 devbox）。devbox 建凭据在 2.2.0/2.3.0 两个冻结快照里都没有——
#: 它是 2.3.1rc1 新增、以 help/api 基线（200）为出厂口径，因此「已发布 = 200」，
#: 任何 202 都是相对已发布基线的 break。路径/方法以现行契约为准。
_PUBLISHED = {
    **_IN_2_3_0,
    "devbox_credentials_auto_create":
        ("post", "/api/devbox/credentials"),
}


def _released_ops() -> dict[str, tuple[str, str]]:
    data = json.loads(_RELEASED.read_text(encoding="utf-8"))
    out: dict[str, tuple[str, str]] = {}
    for path, item in (data.get("paths") or {}).items():
        for method, op in item.items():
            if isinstance(op, dict) and op.get("operationId"):
                out[str(op["operationId"])] = (str(method).lower(), path)
    return out


# ── 已发布索引：operation 身份（id/方法/路径）──────────────────────────────
def test_released_2_3_0_index_pins_the_published_operations():
    data = json.loads(_RELEASED.read_text(encoding="utf-8"))
    assert str(data.get("version", "")).startswith("2.3"), "快照版本不符"
    ops = _released_ops()
    missing = sorted(set(_IN_2_3_0) - set(ops))
    assert not missing, f"2.3.0 已发布快照缺少 operation: {missing}"
    for oid, (method, path) in _IN_2_3_0.items():
        assert ops[oid] == (method, path), f"{oid} 已发布身份漂移: {ops[oid]}"


def test_devbox_operation_contract_is_the_checked_in_baseline_not_a_snapshot():
    """devbox 建凭据不在任何冻结快照里：其「已发布」口径 = help/api 基线的 200。

    这条断言把口径固定下来：若日后有人把该端点登记进 released 快照，或把基线改成
    202，必须显式更新本测试与设计文档 §10.22.12，不能静默变更。
    """
    for snap in sorted(_RELEASED.parent.glob("*.json")):
        ops = {}
        for path, item in (json.loads(snap.read_text(encoding="utf-8")).get("paths")
                           or {}).items():
            for method, op in item.items():
                if isinstance(op, dict) and op.get("operationId"):
                    ops[str(op["operationId"])] = (method, path)
        assert "devbox_credentials_auto_create" not in ops, (
            f"devbox 建凭据已进入冻结快照 {snap.name}——请同步更新 A14 契约表与基线口径")
    baseline = json.loads(
        (_REPO / "help" / "api" / "openapi-baseline.json").read_text(encoding="utf-8"))
    op = baseline["paths"]["/api/devbox/credentials"]["post"]
    assert op["operationId"] == "devbox_credentials_auto_create"
    assert "200" in op["responses"] and "202" not in op["responses"], (
        "已发布基线必须是 200，不得是 202")


# ── 现行 OpenAPI：已发布路径仍在、身份不变、状态码未被改成 202 ──────────────
def test_live_openapi_keeps_published_operation_identity():
    from src.api.grape_server import app

    spec = app.openapi()
    for oid, (method, path) in _PUBLISHED.items():
        item = spec["paths"].get(path) or {}
        op = item.get(method)
        assert op is not None, f"已发布端点消失: {method.upper()} {path}"
        assert op.get("operationId") == oid, (
            f"{method.upper()} {path} operationId 漂移: {op.get('operationId')} != {oid}")


def test_published_endpoints_stay_200_and_are_never_202():
    from src.api.grape_server import app

    spec = app.openapi()
    offenders: list[str] = []
    for oid, (method, path) in _PUBLISHED.items():
        responses = (spec["paths"][path][method].get("responses") or {})
        codes = {str(c) for c in responses}
        if "200" not in codes:
            offenders.append(f"{oid}: missing 200 {sorted(codes)}")
        if "202" in codes:
            offenders.append(f"{oid}: published 200 was changed to 202")
    assert not offenders, offenders


# ── DevBox：templates_detected 类型保持 integer + deprecated ────────────────
def test_devbox_templates_detected_stays_integer_and_deprecated():
    from src.api.grape_server import app

    spec = app.openapi()
    op = spec["paths"]["/api/devbox/credentials"]["post"]
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    ref = schema.get("$ref")
    if ref:
        schema = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    props = schema["properties"]
    assert {"job_id", "status"} <= set(props), "200 响应缺 additive job_id/status"
    field = props["templates_detected"]
    assert field.get("type") == "integer", "templates_detected 类型不得从 int 改掉"
    assert field.get("deprecated") is True, "deprecated 标记必须保留"
    # 不得退化成数组（历史文档曾误写恒 []）
    assert field.get("type") != "array"
    assert "0" in (field.get("description") or ""), "弃用说明应写明过渡期恒返回 0"


# ── 软提交：无在线 Worker = 200 形状（queued），绝不再 409 ──────────────────
def _raise_409(error_code: str, error_group: str = ""):
    from fastapi import HTTPException

    def _guard(*_a, **_k):
        detail = {"code": error_code, "error_code": error_code,
                  "http_status": 409, "executor_count": 0}
        if error_group:
            detail["error_group"] = error_group
        raise HTTPException(status_code=409, detail=detail)
    return _guard


def test_offline_worker_soft_submit_returns_queued_not_409(monkeypatch):
    """已发布 settings scan/check 的入口语义：无 Worker → 200 + queued（additive）。"""
    from src.domains.mgmt import job_submission, public

    enqueued: list = []
    monkeypatch.setattr(public, "enqueue_sandbox_worker_job",
                        lambda *a, **k: enqueued.append((a, k)) or "scan-job-queued")

    for job_type, error_code in (("scan", "NO_SCAN_EXECUTOR"),
                                 ("check_template", "NO_TEMPLATE_CHECK_EXECUTOR")):
        service = job_submission.JobSubmissionService(
            require_executor=_raise_409(error_code, "WORKER_OFFLINE"))
        sub = service.submit_soft("provider-1", job_type, created_by="u",
                                  payload={"template_id": "tpl-1"})
        assert sub.status == "queued", f"{job_type} 不得把 200 改 409/202"
        assert sub.reason == error_code
        assert sub.job_id == "scan-job-queued"
        assert sub.executor == "worker"
    assert len(enqueued) == 2, "无 Worker 时 job 必须入队等 claim"


def test_capability_mismatch_keeps_409_and_enqueues_nothing(monkeypatch):
    """409 仅用于能力不匹配：稳定 error_code 原样透出，且不建 job。"""
    from fastapi import HTTPException

    from src.domains.mgmt import job_submission, public

    calls: list = []
    monkeypatch.setattr(public, "enqueue_sandbox_worker_job",
                        lambda *a, **k: calls.append((a, k)) or "should-not-enqueue")

    service = job_submission.JobSubmissionService(
        require_executor=_raise_409("NO_MATCHING_CAPABILITY"))
    with pytest.raises(HTTPException) as ei:
        service.submit_soft("provider-1", "check_template", created_by="u",
                            payload={"template_id": "tpl-1"})
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "NO_MATCHING_CAPABILITY"
    assert "error_group" not in ei.value.detail, "能力不匹配不是 WORKER_OFFLINE"
    assert calls == [], "能力不匹配是终态不可执行，不得入队"


# ── 404：跨账号与不存在同形，不泄露存在性、零触碰 victim ────────────────────
def _task_of_user_a() -> dict:
    return {"user_id": "1001", "account": "user-a", "repo_key": "",
            "has_runtime": False, "runtime_credential_id": 0, "host_name": ""}


def _visibility_of_user_b() -> dict:
    return {"admin": False, "user_id": "2002", "username": "user-b",
            "credential_ids": set(), "device_names": set(), "repo_keys": set()}


def _call_cancel_and_converge(monkeypatch, task_id: str) -> list[tuple[int, object]]:
    from src.domains.runtime import task_access as ta
    from src.domains.runtime.routes import runtime as rr

    monkeypatch.setattr(ta, "load_user_visibility",
                        lambda user: _visibility_of_user_b())
    touched: list = []
    monkeypatch.setattr(rr.service, "cancel_task",
                        lambda tid: touched.append(("cancel", tid)))
    monkeypatch.setattr(rr.service, "converge_event_to_task",
                        lambda tid: touched.append(("converge", tid)))
    out: list[tuple[int, object]] = []
    for fn in (rr.cancel_task, rr.converge_event):
        with pytest.raises(Exception) as ei:
            fn(task_id, {"id": "2002", "username": "user-b"})
        exc = ei.value
        out.append((int(getattr(exc, "status_code", 0) or 0),
                    getattr(exc, "detail", None)))
    assert touched == [], "归属拒绝前不得触碰 victim 任务"
    return out


def test_cross_account_404_does_not_leak_existence(monkeypatch):
    from src.domains.runtime import task_access as ta

    monkeypatch.setattr(ta, "_load_task_read_anchors",
                        lambda task_id: _task_of_user_a())
    out = _call_cancel_and_converge(monkeypatch, "task-of-a")
    for status, detail in out:
        assert status == 404
        assert detail == "not found", "404 不得泄露归属/存在性原因"


def test_unknown_and_cross_account_tasks_are_indistinguishable(monkeypatch):
    """不存在（task_not_found）与跨账号（cross_account）响应必须同形。"""
    from src.domains.runtime import task_access as ta

    monkeypatch.setattr(ta, "_load_task_read_anchors",
                        lambda task_id: _task_of_user_a())
    cross = _call_cancel_and_converge(monkeypatch, "task-of-a")

    monkeypatch.setattr(ta, "_load_task_read_anchors", lambda task_id: None)
    unknown = _call_cancel_and_converge(monkeypatch, "task-of-a")
    assert cross == unknown, "调用方不得据响应区分「不存在」与「不是你的」"


def test_contract_artifacts_are_consistent_for_templates_detected():
    """help/api 基线与壳副本对 templates_detected 的口径必须一致（int 0，不是 []）。"""
    for rel in ("help/api/openapi-baseline.json",
                "src/api/frontend/shell/openapi.json"):
        text = (_REPO / rel).read_text(encoding="utf-8")
        assert "templates_detected is deprecated, always 0 (int)" in text, rel
        assert "always []" not in text, f"{rel} 仍把 templates_detected 写成数组"