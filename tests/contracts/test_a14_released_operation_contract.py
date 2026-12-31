from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_RELEASED = _REPO / "contracts" / "released" / "2.3.0.json"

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


def test_released_2_3_0_index_pins_the_published_operations():
    data = json.loads(_RELEASED.read_text(encoding="utf-8"))
    assert str(data.get("version", "")).startswith("2.3"), "快照版本不符"
    ops = _released_ops()
    missing = sorted(set(_IN_2_3_0) - set(ops))
    assert not missing, f"2.3.0 已发布快照缺少 operation: {missing}"
    for oid, (method, path) in _IN_2_3_0.items():
        assert ops[oid] == (method, path), f"{oid} 已发布身份漂移: {ops[oid]}"


def test_devbox_operation_contract_is_the_checked_in_baseline_not_a_snapshot():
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
    assert field.get("type") != "array"
    assert "0" in (field.get("description") or ""), "弃用说明应写明过渡期恒返回 0"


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


def test_runtime_task_cancel_and_converge_keep_released_200_semantics(monkeypatch):
    from src.domains.runtime.routes import runtime as rr

    task = {"id": "task-of-a", "event_type": "", "event_seq": ""}
    from src.domains.runtime import task_access as ta
    monkeypatch.setattr(ta, "_load_task_read_anchors", lambda task_id: {
        "user_id": "2002", "account": "user-b", "repo_key": "",
        "has_runtime": False, "runtime_credential_id": 0, "host_name": ""})
    monkeypatch.setattr(ta, "load_user_visibility", lambda user: {
        "admin": False, "user_id": "2002", "username": "user-b",
        "credential_ids": set(), "device_names": set(), "repo_keys": set()})
    monkeypatch.setattr(rr.service, "get_task", lambda tid: task)
    touched: list = []
    monkeypatch.setattr(rr.service, "cancel_task",
                        lambda tid: touched.append(("cancel", tid)))
    monkeypatch.setattr(rr.service, "converge_event_to_task",
                        lambda tid: (touched.append(("converge", tid)), {"status": "ok"})[1])
    user_b = {"id": "2002", "username": "user-b"}

    assert rr.cancel_task("task-of-a", user_b)["status"] == "cancelled"
    assert rr.converge_event("task-of-a", user_b)["status"] == "ok"
    assert touched == [("cancel", "task-of-a"), ("converge", "task-of-a")]


def test_runtime_task_missing_row_keeps_legacy_404_shape(monkeypatch):
    from fastapi import HTTPException
    from src.domains.runtime.routes import runtime as rr

    monkeypatch.setattr(rr.service, "get_task", lambda tid: None)
    for fn in (rr.cancel_task, rr.converge_event):
        with pytest.raises(HTTPException) as ei:
            fn("task-missing", {"id": "2002", "username": "user-b"})
        assert ei.value.status_code == 404
        assert ei.value.detail == {"code": 404, "message": "任务不存在"}


def test_contract_artifacts_are_consistent_for_templates_detected():
    for rel in ("help/api/openapi-baseline.json",
                "src/api/frontend/shell/openapi.json"):
        text = (_REPO / rel).read_text(encoding="utf-8")
        assert "templates_detected is deprecated, always 0 (int)" in text, rel
        assert "always []" not in text, f"{rel} 仍把 templates_detected 写成数组"