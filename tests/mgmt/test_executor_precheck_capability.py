"""Executor precheck capability snapshot（§10.23.9）：heartbeat/claim 落库后只读三态。

并入 admin_worker_capability_fields：admin 列表 / Provider 行的能力字段渲染（不伪造、缺失即 unknown）。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import src.domains.mgmt.admin.executor_precheck as ep
from src.kernel import db_registry
from src.kernel.worker_job_contract import (
    ALL_JOB_TYPES,
    CAPABILITY_JOB_TYPES,
    LEGACY_JOB_TYPES,
)


def _admin():
    return {"id": 9, "username": "console-admin", "token_type": "admin"}


def _iso(offset_sec: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_sec)).isoformat()


@pytest.fixture(autouse=True)
def _baseline(monkeypatch):
    monkeypatch.setattr(ep, "worker_expected_version", lambda: "h-current")


@pytest.fixture()
def provider(monkeypatch):
    """真建一个 global Provider + sandbox credential + primary 绑定（走真实入口）。"""
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )
    from src.kernel import crypto, worker_package

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    out = admin_create_global_worker(
        GlobalWorkerBody(name="cap-ep-" + uuid.uuid4().hex[:8], platform="cubesandbox",
                         provider_mode="new", endpoint="https://cube.example.test",
                         api_key="test-key", max_sandboxes=5, template_governance="review"),
        request=None, admin=_admin())
    pid = str(out["provider_id"])
    cid = int(out["id"])
    try:
        yield pid, cid
    finally:
        with db_registry.cursor_for("mgmt", write=True) as c:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))


def _cap(cid: int) -> dict:
    return ep.worker_capability_fields([{"credential_id": cid}]).get(cid) or {}


def _declare(cid: int, version: str, job_types, offset_sec: int = 0) -> None:
    from src.domains.mgmt.public import update_sandbox_worker_capabilities

    update_sandbox_worker_capabilities(cid, worker_version=version,
                                       job_types=list(job_types),
                                       updated_at=_iso(offset_sec))


# ── 写入：heartbeat / claim ──────────────────────────────────────────────────
def test_heartbeat_declaration_is_readable_as_available(provider, monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        admin_list_sandbox_inventory,
    )
    from src.domains.runtime.routes import runtime as rt

    pid, cid = provider
    monkeypatch.setattr(rt, "_client_ip", lambda _r: "127.0.0.1")
    body = rt.HeartbeatBody(runtime_ids=[], worker_version="h-current",
                            capabilities={"job_types": list(ALL_JOB_TYPES)})
    rt._heartbeat_impl(body, SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")), cid)
    row = _cap(cid)

    assert row["worker_version"] == "h-current"
    assert row["supported_job_types"] == list(ALL_JOB_TYPES)
    assert row["missing_job_types"] == []
    assert row["upgrade_required"] is False
    assert row["upgrade_state"] == "ok"
    assert row["worker_version_stale"] is False
    assert row["capability_source"] == "heartbeat"

    data = admin_list_sandbox_inventory(admin=_admin())
    wrow = next(w for w in (data.get("workers") or [])
                if int(w.get("credential_id") or 0) == cid)
    prow = next(p for p in (data.get("providers") or [])
                if str(p.get("provider_id")) == pid)
    assert wrow["supported_job_types"] == list(ALL_JOB_TYPES)
    assert wrow["missing_job_types"] == []
    assert prow["upgrade_state"] == "ok"


def test_heartbeat_version_without_capabilities_is_unknown(provider, monkeypatch):
    from src.domains.runtime.routes import runtime as rt

    _pid, cid = provider
    monkeypatch.setattr(rt, "_client_ip", lambda _r: "127.0.0.1")
    body = rt.HeartbeatBody(runtime_ids=[], worker_version="h-current")
    rt._heartbeat_impl(body, SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")), cid)

    row = _cap(cid)
    assert row["worker_version"] == "h-current"
    assert row["supported_job_types"] is None
    assert row["missing_job_types"] is None
    assert row["upgrade_required"] is None
    assert row["upgrade_state"] == "unknown"


def test_claim_declaration_is_persisted_and_reports_missing(provider, monkeypatch):
    import src.domains.contracts.sandbox_control as sc
    from src.domains.runtime.routes import runtime as rt

    _pid, cid = provider
    monkeypatch.setattr(sc, "sandbox_provider_ids_by_credential", lambda _cid: [])
    out = rt.runtime_claim_probe_job(
        body={"capabilities": {"job_types": list(LEGACY_JOB_TYPES)},
              "worker_version": "h-legacy"},
        cred=SimpleNamespace(id=cid, owner_name="", owner_id=""))
    assert out["reason"] == "NO_PROVIDER_BOUND"

    row = _cap(cid)
    assert row["worker_version"] == "h-legacy"
    assert row["supported_job_types"] == list(LEGACY_JOB_TYPES)
    assert row["missing_job_types"] == list(CAPABILITY_JOB_TYPES)
    assert row["upgrade_required"] is True
    assert row["upgrade_state"] == "upgrade_required"


def test_stale_declaration_is_unknown(provider):
    _pid, cid = provider
    _declare(cid, "h-current", ALL_JOB_TYPES, offset_sec=-10_000)

    row = _cap(cid)
    assert row["worker_version"] == "h-current"
    assert row["supported_job_types"] is None
    assert row["missing_job_types"] is None
    assert row["upgrade_required"] is None
    assert row["upgrade_state"] == "unknown"
    assert row["capability_source"] == "unknown"


def test_old_worker_empty_columns_are_unknown(provider):
    _pid, cid = provider

    row = _cap(cid)
    assert row["worker_version"] == ""
    assert row["supported_job_types"] is None
    assert row["missing_job_types"] is None
    assert row["upgrade_required"] is None
    assert row["upgrade_state"] == "unknown"
    assert row["capability_source"] == "unknown"


def test_worker_without_provider_row_is_unknown():
    cid = 970000 + int(uuid.uuid4().int % 9999)

    row = _cap(cid)
    assert row["worker_version"] == ""
    assert row["supported_job_types"] is None
    assert row["missing_job_types"] is None
    assert row["upgrade_required"] is None
    assert row["capability_source"] == "unknown"


def test_provider_capability_union_and_upgrade_count():
    old = {"credential_id": 1, "role": "primary", "worker_version": "h-old",
           "worker_version_stale": True, "supported_job_types": list(LEGACY_JOB_TYPES),
           "missing_job_types": list(CAPABILITY_JOB_TYPES), "upgrade_required": True,
           "upgrade_state": "upgrade_required", "capability_source": "heartbeat"}
    new = {"credential_id": 2, "role": "member", "worker_version": "h-current",
           "worker_version_stale": False, "supported_job_types": list(CAPABILITY_JOB_TYPES),
           "missing_job_types": [], "upgrade_required": False,
           "upgrade_state": "ok", "capability_source": "heartbeat"}

    out = ep.provider_capability_fields([old, new])
    assert out["worker_version"] == "h-old", "Provider 显示 primary Worker 版本"
    assert out["upgrade_required_count"] == 1
    assert out["upgrade_required"] is True
    assert out["missing_job_types"] == [], "任一 Worker 支持即 Provider 可执行该 job_type"
    assert out["upgrade_state"] == "upgrade_required"
    assert {x["credential_id"] for x in out["worker_versions"]} == {1, 2}


# ── 对拍矩阵：worker/executor/llm/effective 四层与 reason（capability 之外不变）──
_MATRIX = (
    ("unknown", 0, "", (), "unknown", "EXECUTOR_UNKNOWN", "unknown", False),
    ("unknown", 0, "", ("common",), "unknown", "EXECUTOR_UNKNOWN", "unknown", False),
    ("none", 0, "", ("common",), "blocked_no_worker", "NO_EXECUTOR", "offline", False),
    ("capability_mismatch", 1, "", ("common",), "capability_mismatch",
     "NO_MATCHING_CAPABILITY", "online", False),
    ("available", 1, "", (), "blocked_no_llm", "LLM_NOT_CONFIGURED", "online", True),
    ("available", 1, "", ("common",), "available", "", "online", True),
    ("busy", 1, "", ("common",), "available", "", "online", True),
    ("none", 0, "pending", ("common",), "blocked_pending_validation",
     "CREDENTIAL_VALIDATION_PENDING", "offline", False),
    ("unknown", 0, "pending", ("common",), "blocked_pending_validation",
     "CREDENTIAL_VALIDATION_PENDING", "unknown", False),
    ("available", 1, "invalid", ("common",), "blocked_invalid_credential",
     "CREDENTIAL_INVALID", "online", True),
)


@pytest.mark.parametrize(
    "exec_state,count,validation,system,effective,reason,worker_state,worker_available",
    _MATRIX)
def test_status_matrix_matches_previous_implementation(
        exec_state, count, validation, system, effective, reason, worker_state,
        worker_available):
    pid = "matrix-provider"
    snap = {"executor_count": count, "executor_state": exec_state,
            "executor_last_seen": "", "executor_worker_name": "",
            "executor_platform": "cubesandbox", "executor_bound_count": count,
            "connection_status": "unknown", "connection_checked_at": "",
            "connection_source": "worker"}
    out = ep.provider_status_fields(
        [pid], {pid: snap},
        llm_inputs={pid: {"engine_types": [], "scope": "global",
                          "primary_credential_id": 1}},
        validations={pid: {"validation_status": validation}},
        system_llm_engines=list(system))[pid]

    assert (out["effective_state"], out["reason"], out["worker_state"],
            out["worker_available"]) == (effective, reason, worker_state,
                                         worker_available)


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_admin_worker_capability_fields.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

@pytest.fixture()
def provider_fields(monkeypatch):
    """真建一个 global Provider + sandbox credential + primary 绑定（走真实入口）。"""
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )
    from src.kernel import crypto, worker_package

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    out = admin_create_global_worker(
        GlobalWorkerBody(name="gw-cap-" + uuid.uuid4().hex[:8], platform="cubesandbox",
                         provider_mode="new", endpoint="https://cube.example.test",
                         api_key="test-key", max_sandboxes=5, template_governance="review"),
        request=None, admin=_admin())
    pid = str(out["provider_id"])
    cid = int(out["id"])
    try:
        yield pid, cid
    finally:
        _cleanup(pid)


def _cleanup(pid: str) -> None:
    from src.kernel import db_registry

    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("SELECT credential_id FROM grape_t_sandbox_provider_workers "
                  "WHERE provider_id=?", (pid,))
        cids = [r[0] for r in (c.fetchall() or [])]
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        for cid in cids:
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))


@pytest.fixture()
def _baseline_fields(monkeypatch):
    """能力阈值固定为 h-current，避免测试依赖部署树的 manifest 指纹。"""
    import src.domains.mgmt.admin.executor_precheck as ep
    monkeypatch.setattr(ep, "worker_expected_version", lambda: "h-current")


def _list_worker(pid: str, cid: int) -> tuple[dict, dict, dict]:
    from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory

    data = admin_list_sandbox_inventory(admin=_admin())
    prow = next(p for p in (data.get("providers") or []) if str(p.get("provider_id")) == pid)
    wrow = next(w for w in (data.get("workers") or []) if int(w.get("credential_id") or 0) == cid)
    return data, prow, wrow


def test_declared_capabilities_render_on_worker_and_provider(provider_fields, _baseline_fields):
    pid, cid = provider_fields
    _declare(cid, "h-current", ALL_JOB_TYPES)

    _, prow, wrow = _list_worker(pid, cid)

    assert wrow["worker_version"] == "h-current"
    assert wrow["worker_version_stale"] is False
    assert wrow["supported_job_types"] == list(ALL_JOB_TYPES)
    assert wrow["missing_job_types"] == []
    assert wrow["upgrade_required"] is False
    assert wrow["upgrade_state"] == "ok"
    assert wrow["capability_source"] == "heartbeat"
    assert wrow["capability_evidence"]["declared_job_types"] == list(ALL_JOB_TYPES)
    assert wrow["upgrade_hint"]["doc"] == "docs/design/global-workers.md"
    assert wrow["upgrade_hint"]["expected_version"] == "h-current"

    assert prow["worker_version"] == "h-current"
    assert prow["upgrade_required_count"] == 0
    assert prow["upgrade_required"] is False
    assert prow["upgrade_state"] == "ok"


def test_declared_legacy_only_marks_upgrade_required(provider_fields, _baseline_fields):
    pid, cid = provider_fields
    _declare(cid, "h-legacy", LEGACY_JOB_TYPES)

    _, prow, wrow = _list_worker(pid, cid)

    assert wrow["worker_version"] == "h-legacy"
    assert wrow["worker_version_stale"] is True
    assert wrow["supported_job_types"] == list(LEGACY_JOB_TYPES)
    assert wrow["missing_job_types"] == list(CAPABILITY_JOB_TYPES)
    assert wrow["upgrade_required"] is True
    assert wrow["upgrade_state"] == "upgrade_required"

    assert prow["upgrade_required_count"] == 1
    assert prow["upgrade_required"] is True
    assert prow["upgrade_state"] == "upgrade_required"


def test_missing_declaration_is_unknown_not_unsupported(provider_fields, _baseline_fields):
    pid, cid = provider_fields

    _, prow, wrow = _list_worker(pid, cid)

    assert wrow["worker_version"] == ""
    assert wrow["supported_job_types"] is None, "没上报不得返回空数组冒充不支持"
    assert wrow["missing_job_types"] is None
    assert wrow["upgrade_required"] is None
    assert wrow["upgrade_state"] == "unknown"
    assert wrow["capability_source"] == "unknown"
    assert prow["upgrade_state"] in ("unknown", "no_worker")

