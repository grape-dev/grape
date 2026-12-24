"""Worker job 契约单一口径（文档 §10.22 / §10.23）：心跳 / 租约 / claim / 退避 / 能力。

并入 worker_capability_negotiation（能力协商不投递未声明类型）与
job_submission_service（统一提交入口 409/503/成功形状）。"""
from __future__ import annotations

import pytest

from src.kernel import worker_job_contract as c

# 合并导入（来自并入的同族测试文件）
from datetime import datetime, timezone

import src.domains.mgmt.public as mg

from src.kernel import db_registry

from fastapi import HTTPException

from src.domains.mgmt.job_submission import (
    JobSubmissionService,
    job_policy,
    submit_worker_job,
)



def test_heartbeat_is_single_source(monkeypatch):
    monkeypatch.delenv("WORKER_HEARTBEAT_SEC", raising=False)
    monkeypatch.delenv("PROBE_EXECUTOR_TTL_SEC", raising=False)
    assert c.worker_heartbeat_seconds() == 120

    from src.domains.mgmt.admin.executor_precheck import executor_ttl_seconds
    assert executor_ttl_seconds() == c.worker_heartbeat_seconds(), \
        "executor precheck TTL 必须与心跳常量同源"

    monkeypatch.setenv("WORKER_HEARTBEAT_SEC", "45")
    assert executor_ttl_seconds() == 45
    assert c.worker_heartbeat_seconds() == 45


def test_legacy_ttl_env_still_read(monkeypatch):
    monkeypatch.delenv("WORKER_HEARTBEAT_SEC", raising=False)
    monkeypatch.setenv("PROBE_EXECUTOR_TTL_SEC", "33")
    assert c.worker_heartbeat_seconds() == 33


def test_claim_lease_is_five_heartbeats(monkeypatch):
    monkeypatch.delenv("WORKER_CLAIM_LEASE_SEC", raising=False)
    monkeypatch.delenv("PROBE_LEASE_SECONDS", raising=False)
    monkeypatch.setenv("WORKER_HEARTBEAT_SEC", "120")
    assert c.worker_claim_lease_seconds() == 600, "默认租约 = 5 × 心跳（历史 600s 语义保留）"
    # timeout_s 覆盖 + clamp 30..3600
    assert c.worker_claim_lease_seconds(5) == 30
    assert c.worker_claim_lease_seconds(99999) == 3600
    assert c.worker_claim_lease_seconds(120) == 120


def test_claim_limit_default_and_cap():
    assert c.claim_limit(None) == 1
    assert c.claim_limit(0) == 1
    assert c.claim_limit(7) == 7
    assert c.claim_limit(1000) == 100
    assert c.CLAIM_LIMIT_MAX == 100


def test_retry_backoff_schedule_and_cap():
    assert [c.retry_backoff_seconds(n) for n in (1, 2, 3, 4)] == [5, 15, 60, 300]
    assert c.retry_backoff_seconds(5) == 600
    assert c.retry_backoff_seconds(99) == 600


def test_retry_decision_terminal_states():
    assert c.retry_decision(1, 5) == ("queued", 5)
    assert c.retry_decision(4, 5) == ("queued", 300)
    assert c.retry_decision(5, 5) == ("dead_letter", 0)
    assert c.retry_decision(1, 5, retryable=False) == ("dead_letter", 0)


def test_capability_legacy_worker_only_gets_legacy_types():
    allowed, reason = c.declared_job_types(None, "")
    assert allowed == list(c.LEGACY_JOB_TYPES)
    assert "check_template" not in allowed and "kill_sandbox" not in allowed
    assert reason == ""


def test_capability_new_types_need_version():
    allowed, reason = c.declared_job_types(
        {"job_types": ["probe", "check_template", "kill_sandbox"]}, "")
    assert allowed == ["probe"], "无版本不得投递新类型"
    assert reason == "WORKER_CAPABILITY_REQUIRES_VERSION"

    allowed2, reason2 = c.declared_job_types(
        {"job_types": ["probe", "check_template"]}, "h-123")
    assert allowed2 == ["probe", "check_template"] and reason2 == ""


def test_claim_reason_explains_empty_claim():
    assert c.claim_reason(["kill_sandbox"], ["probe", "scan"]) == "NO_CAPABLE_JOB"
    assert c.claim_reason(["probe"], ["probe"]) == ""
    assert c.claim_reason([], ["probe"]) == ""


def test_claim_request_options_normalizes(monkeypatch):
    """claim body → (limit, timeout_s, capabilities, allowed) 的唯一解析口径。"""
    from src.kernel.worker_job_contract import claim_request_options

    monkeypatch.delenv("WORKER_HEARTBEAT_SEC", raising=False)
    monkeypatch.delenv("WORKER_CLAIM_LEASE_SEC", raising=False)
    monkeypatch.delenv("PROBE_LEASE_SECONDS", raising=False)
    o = claim_request_options({
        "limit": 1000, "timeout_s": 5, "worker_version": "h-1",
        "capabilities": {"job_types": ["probe", "kill_sandbox"]},
        "platforms": ["cubesandbox"], "worker_name": " w1 ",
    })
    assert o["limit"] == 100, "limit 上限 100"
    assert o["lease_seconds"] == 30, "timeout_s 下限 30"
    assert o["capabilities"]["job_types"] == ["probe", "kill_sandbox"]
    assert o["allowed_job_types"] == ["probe", "kill_sandbox"]
    assert o["worker_name"] == "w1"
    scalar = claim_request_options({"platforms": "cubesandbox"})
    assert scalar["platforms"] == ["cubesandbox"], "标量字符串不得被逐字符拆分"

    legacy = claim_request_options(None)
    assert legacy["limit"] == 1 and legacy["lease_seconds"] == 600
    assert legacy["allowed_job_types"] == list(__import__(
        "src.kernel.worker_job_contract", fromlist=["LEGACY_JOB_TYPES"]).LEGACY_JOB_TYPES)


# upgrade_worker 已移除：Worker 自升级只由 agent.py 心跳自动完成，不再是 job 类型。
def test_upgrade_worker_job_type_is_removed():
    assert "upgrade_worker" not in c.CAPABILITY_JOB_TYPES
    assert "upgrade_worker" not in c.ALL_JOB_TYPES
    assert not hasattr(c, "UPGRADE_JOB_TYPE")


def test_unknown_capability_is_not_delivered():
    allowed, reason = c.declared_job_types({"job_types": ["probe", "upgrade_worker"]}, "h-abc")
    assert allowed == ["probe"] and reason == "", \
        "未登记的 job 类型不得进入投递白名单"


def test_enqueue_rejects_job_type_outside_contract():
    """入队入口必须 fail-closed：白名单外的 job_type 一律 ValueError，不得落库。"""
    from src.domains.mgmt import public as mg

    with pytest.raises(ValueError, match="job_type"):
        mg.enqueue_sandbox_worker_job("provider-deadbeef", "not_a_job_type")


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_worker_capability_negotiation.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

PID = "cap-prov"


PID2 = "cap-prov-2"


NOW = datetime.now(timezone.utc).isoformat()


def _seed(job_type: str) -> str:
    jid = f"cap-job-{job_type}"
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID, "cap", "devbox", "", "", "{}", 1, 10, "cap", 0, "valid"))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, created_by, "
                  "created_at, updated_at, executor, job_type, attempt, payload_json) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (jid, PID, "", "", "queued", "admin", NOW, NOW, "worker", job_type, 0,
                   "{}"))
    return jid


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        for _pid in (PID, PID2):
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (_pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (_pid,))


def test_new_job_type_not_delivered_to_legacy_worker():
    _seed("kill_sandbox")
    assert mg.claim_sandbox_probe_job(
        [PID], worker_name="old-worker", credential_id=1) == [], \
        "老 Worker（无 capabilities）不得拿到 kill_sandbox"
    # 声明了能力但没版本的 Worker 同样不投递（版本不可信）
    assert mg.claim_sandbox_probe_job(
        [PID], worker_name="vless", credential_id=1, worker_version="",
        capabilities={"job_types": ["kill_sandbox"]}) == []


def test_new_job_type_delivered_when_declared_with_version():
    jid = _seed("kill_sandbox")
    jobs = mg.claim_sandbox_probe_job(
        [PID], worker_name="new-worker", credential_id=1, worker_version="h-abc",
        capabilities={"job_types": ["probe", "kill_sandbox"]})
    assert jobs and jobs[0]["job_id"] == jid
    assert jobs[0]["job_type"] == "kill_sandbox"


def test_legacy_job_type_never_delivered_outside_declared_set():
    _seed("scan")
    assert mg.claim_sandbox_probe_job(
        [PID], worker_name="w", credential_id=1, worker_version="h-abc",
        capabilities={"job_types": ["kill_sandbox"]}) == [], \
        "声明能力是白名单：未声明的 scan 不得投递"


def test_claim_respects_limit_and_returns_list():
    """limit 在跨 provider 时生效；同 provider 仍串行（既有不变量）。"""
    _seed("probe")
    _seed_second_provider()
    jobs = mg.claim_sandbox_probe_job([PID, PID2], worker_name="w", credential_id=1, limit=2)
    assert len(jobs) == 2, "limit=2 且两个 provider 各有 queued → 应取两条"
    assert {j["provider_id"] for j in jobs} == {PID, PID2}
    assert all(j["status"] == "running" for j in jobs)
    # 同 provider 已有 running：limit 再大也只能取另一个 provider 的
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, created_by, "
                  "created_at, updated_at, executor, job_type, attempt) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  ("cap-same-prov-2", PID, "tpl-x", "", "queued", "admin",
                   NOW, NOW, "worker", "probe", 0))
    more = mg.claim_sandbox_probe_job([PID], worker_name="w2", credential_id=2, limit=5)
    assert more == [], "同 provider 串行：已有 running 时不得再 claim"
    # 上限 clamp：请求 1000 也只按 100 处理
    from src.kernel.worker_job_contract import claim_limit
    assert claim_limit(1000) == 100


def _seed_second_provider() -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID2,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID2,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID2, "cap2", "devbox", "", "", "{}", 1, 10, "cap2", 0, "valid"))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, created_by, "
                  "created_at, updated_at, executor, job_type, attempt, payload_json) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("cap-job-2", PID2, "", "", "queued", "admin", NOW, NOW,
                   "worker", "probe", 0, "{}"))


def test_queue_depth_helper_lists_queued_types():
    _seed("cleanup")
    assert mg.queued_sandbox_worker_job_types([PID]) == ["cleanup"]


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_job_submission_service.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

def _snapshot(count: int, state: str) -> dict:
    return {"executor_count": count, "executor_state": state}


def test_guard_rejects_without_executor(monkeypatch):
    from src.domains.mgmt.admin import executor_precheck

    monkeypatch.setattr(
        executor_precheck, "provider_executor_snapshots",
        lambda provider_ids: {str(p): _snapshot(0, "none") for p in provider_ids})
    runs: list = []
    service = JobSubmissionService(
        run_job=lambda *args, **kwargs: runs.append((args, kwargs)) or {"ok": True})

    with pytest.raises(HTTPException) as exc:
        service.submit("provider-1", "scan", created_by="admin")

    assert exc.value.status_code == 409
    assert exc.value.detail["error_code"] == "NO_SCAN_EXECUTOR"
    assert "scan is Worker-pull only" in exc.value.detail["message"]
    assert runs == [], "无执行器时仍入了队"


@pytest.mark.parametrize("error, message", [
    ("", "worker scan failed; worker update required"),
    ("worker job timed out", "worker job timed out"),
])
def test_enqueue_failure_maps_to_503(error, message):
    service = JobSubmissionService(
        require_executor=lambda *args, **kwargs: _snapshot(1, "available"),
        run_job=lambda *args, **kwargs: {"ok": False, "job_id": "job-1",
                                         "error": error})

    with pytest.raises(HTTPException) as exc:
        service.submit("provider-1", "scan")

    assert exc.value.status_code == 503
    assert exc.value.detail == {"code": 503, "error_code": "SCAN_FAILED",
                                "message": message}


def test_success_returns_normalized_submission():
    seen: dict = {}

    def guard(provider_id, **kwargs):
        seen["guard"] = (provider_id, kwargs)
        return _snapshot(1, "available")

    def run_job(provider_id, job_type, **kwargs):
        seen["job"] = (provider_id, job_type, kwargs)
        return {"ok": True, "job_id": "job-9",
                "result": {"status": "ok", "error": ""}}

    service = JobSubmissionService(require_executor=guard, run_job=run_job)
    submission = submit_worker_job("provider-1", "check_template", created_by="u",
                                   payload={"template_id": "tpl-1"},
                                   service=service)

    assert (submission.job_id, submission.status, submission.executor) == (
        "job-9", "succeeded", "worker")
    assert submission.result == {"status": "ok", "error": ""}
    assert submission.response() == {"job_id": "job-9", "status": "succeeded",
                                     "executor": "worker"}
    assert seen["guard"] == (
        "provider-1",
        {"error_code": "NO_TEMPLATE_CHECK_EXECUTOR",
         "message": job_policy("check_template").guard_message})
    assert seen["job"] == (
        "provider-1", "check_template",
        # A4：入口必须显式请求 pending 语义（请求内等待上界到点转 queued）
        {"created_by": "u", "timeout_sec": 120,
         "payload": {"template_id": "tpl-1"}, "pending_on_timeout": True})


def test_job_policies_keep_entry_point_error_codes():
    scan = job_policy("scan")
    check = job_policy("check_template")
    assert scan.guard_error_code == "NO_SCAN_EXECUTOR"
    assert check.guard_error_code == "NO_TEMPLATE_CHECK_EXECUTOR"
    assert scan.failure_error_code == "SCAN_FAILED"
    assert scan.failure_message == "worker scan failed; worker update required"
    assert check.failure_error_code == "TEMPLATE_CHECK_FAILED"
    assert (check.failure_message
            == "worker template check failed; worker update required")
