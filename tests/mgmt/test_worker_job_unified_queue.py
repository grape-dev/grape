"""唯一队列全链路：probe/scan/cleanup/validate_cred 同表入队 → claim → 完成。

并入 worker_job_retry_dlq（退避 / DLQ / redrive）、worker_job_admin_api（运维面端点）、
worker_job_trace_id（A13 enqueue/claim/report 真实 span 与 traceparent 贯穿）。"""
from __future__ import annotations

import inspect
import time
import uuid
from datetime import datetime, timedelta, timezone

# 合并导入（来自并入的同族测试文件）
import pytest

import src.domains.mgmt.public as mg

from src.kernel import db_registry

from datetime import datetime, timezone

import contextlib

import json

import re

from opentelemetry import trace

from opentelemetry.sdk.trace import TracerProvider

from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


_PID = ""
_NAME = "converge-e2e-worker"
_ADMIN = {"id": 9, "username": "converge-admin", "token_type": "admin"}


def _cleanup(provider_id: str, names=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if provider_id:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?",
                      (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?",
                      (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                      (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        for name in names:
            c.execute("SELECT id FROM runtime_credentials WHERE name=?", (name,))
            row = c.fetchone()
            if row:
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (row[0],))
        db.commit()


def _job_row(job_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT job_type, status, provider_id, result_json FROM "
                  "grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        return c.fetchone()


def test_four_job_types_share_one_queue(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody, admin_create_global_worker, admin_create_probe_job,
        admin_create_scan_job,
    )
    from src.domains.mgmt.public import (
        claim_sandbox_probe_job, enqueue_sandbox_worker_job, report_sandbox_probe_job,
    )
    from src.kernel import crypto, worker_package
    from src.kernel.session_manager import db, db_lock

    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))
    monkeypatch.setattr(
        "src.domains.mgmt.admin.executor_precheck.probe_executor_gate",
        lambda _pid: {"executor_count": 1, "executor_state": "available",
                      "executor_platform": "cubesandbox"})
    monkeypatch.setattr(
        "src.domains.runtime.public.sandbox_provider_capacity_snapshot",
        lambda _ids: [])
    import src.domains.contracts.sandbox_origin as origin_mod
    monkeypatch.setattr(
        origin_mod, "get_sandbox_origin_port",
        lambda: type("P", (), {"bind_probe_sandbox": lambda *a, **k: 1})())

    _cleanup("", names=(_NAME,))
    pid = ""
    try:
        created = admin_create_global_worker(
            GlobalWorkerBody(name=_NAME, platform="cubesandbox", provider_mode="new",
                             endpoint="https://cube.example.test", api_key="test-key",
                             max_sandboxes=5, template_governance="review"),
            request=None, admin=_ADMIN)
        pid = str(created["provider_id"])
        cid = int(created["id"])
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE runtime_credentials SET cred_type='sandbox', "
                      "platform='cubesandbox', status='active' WHERE id=?", (cid,))
            c.execute("INSERT INTO grape_t_sandbox_templates "
                      "(id, name, provider_id, template_id, enabled, source, review_status, "
                      "visibility, probe_status, source_status, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      ("converge-tpl", "probe", pid, "tpl-probe", 0, "admin", "draft",
                       "global", "pending", "ready", "now", "now"))
            c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='pending' "
                      "WHERE id=?", (pid,))
            db.commit()

        capabilities = ["probe", "scan", "cleanup", "validate_cred"]

        def _claim(expected_type):
            jobs = claim_sandbox_probe_job(
                [pid], worker_name="worker:e2e", credential_id=cid,
                worker_version="h-1", capabilities=capabilities, limit=1)
            assert jobs and jobs[0]["job_type"] == expected_type, \
                f"expected {expected_type}, got {jobs}"
            return jobs[0]["job_id"]

        validate_id = enqueue_sandbox_worker_job(
            pid, "validate_cred", created_by="e2e")
        _claim("validate_cred")
        out = report_sandbox_probe_job(
            validate_id, worker_name="worker:e2e", credential_id=cid,
            status="succeeded", result={"status": "ok"})
        assert out["status"] == "succeeded"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT validation_status FROM grape_t_sandbox_provider_config "
                      "WHERE id=?", (pid,))
            assert c.fetchone()[0] == "valid", "validate_cred 回报必须推进 Provider 状态机"

        probe_job = admin_create_probe_job(pid, "converge-tpl", body=None,
                                           admin=_ADMIN, response=None)
        _claim("probe")
        out = report_sandbox_probe_job(
            probe_job["job_id"], worker_name="worker:e2e", credential_id=cid,
            status="succeeded", engines=["hermes"])
        assert out["status"] == "succeeded" and out["probe_status"] == "ok"

        scan_job_id = admin_create_scan_job(pid, admin=_ADMIN)["job_id"]
        _claim("scan")
        out = report_sandbox_probe_job(
            scan_job_id, worker_name="worker:e2e", credential_id=cid, status="succeeded",
            result={"templates": [{"template_id": "tpl-scan-new", "name": "new",
                                   "status": "ready"}]})
        assert out["status"] == "succeeded"
        deadline = time.time() + 5
        counts = None
        while time.time() < deadline:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT scan_total, scan_done, scan_added FROM "
                          "grape_t_sandbox_worker_jobs WHERE id=?", (scan_job_id,))
                counts = c.fetchone()
            if counts and int(counts[1] or 0) > 0:
                break
            time.sleep(0.1)
        assert counts and int(counts[1] or 0) == 1, "scan 回填必须写回同一 job 行"
        assert int(counts[2] or 0) == 1

        cleanup_id = enqueue_sandbox_worker_job(pid, "cleanup", created_by="e2e")
        _claim("cleanup")
        out = report_sandbox_probe_job(
            cleanup_id, worker_name="worker:e2e", credential_id=cid,
            status="succeeded", result={"killed": []})
        assert out["status"] == "succeeded"

        types = {}
        for job_id in (validate_id, probe_job["job_id"], scan_job_id, cleanup_id):
            row = _job_row(job_id)
            assert row and row[1] == "succeeded", f"job {job_id} not terminal: {row}"
            types[row[0]] = job_id
        assert set(types) == {"validate_cred", "probe", "scan", "cleanup"}
        assert len(set(types.values())) == 4
    finally:
        _cleanup(pid, names=(_NAME,))


# ---------------------------------------------------------------------------
# probe_claim_rate 纯派生：同 key / 同窗口 / 同 limit；claim 必写 claimed_at
# ---------------------------------------------------------------------------

def _mk_claim_job(provider_id: str, credential_id: int, claimed_at: str) -> str:
    from src.kernel.session_manager import db, db_lock
    jid = f"rate-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, created_at, updated_at, "
                  "job_type, claim_credential_id, claimed_at, claimed_by) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (jid, provider_id, "", "succeeded", claimed_at, claimed_at,
                   "probe", int(credential_id), claimed_at, "worker:rate"))
        db.commit()
    return jid


def _purge_jobs(provider_id: str) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (provider_id,))
        db.commit()


def test_claim_rate_limit_derived_from_worker_jobs(monkeypatch):
    from src.domains.mgmt.public import acquire_probe_claim_slot
    from src.kernel.session_manager import db, db_lock

    pid = "rate-prov"
    cid, other_cid = 918273, 918274
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    stale = (now - timedelta(seconds=600)).isoformat()
    _purge_jobs(pid)
    try:
        # 1) 窗口内已有一次 claim → 拒绝（limit=1）
        jid = _mk_claim_job(pid, cid, fresh)
        denied = acquire_probe_claim_slot(cid, 2.0)
        assert denied["allowed"] is False and denied["retry_after"] >= 1

        # 2) 不同 credential 互不影响
        assert acquire_probe_claim_slot(other_cid, 2.0)["allowed"] is True

        # 3) 窗口过期 → 放行
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_worker_jobs SET claimed_at=? WHERE id=?",
                      (stale, jid))
            db.commit()
        assert acquire_probe_claim_slot(cid, 2.0)["allowed"] is True

        # 4) 同窗口内第二条 + limit=2：放行；第三条拒绝
        monkeypatch.setenv("PROBE_CLAIM_MAX_PER_WINDOW", "2")
        j2 = _mk_claim_job(pid, cid, fresh)
        assert acquire_probe_claim_slot(cid, 2.0)["allowed"] is True
        _mk_claim_job(pid, cid, fresh)
        assert acquire_probe_claim_slot(cid, 2.0)["allowed"] is False
        monkeypatch.delenv("PROBE_CLAIM_MAX_PER_WINDOW", raising=False)

        # 5) interval=0 关闭限速
        assert acquire_probe_claim_slot(cid, 0)["allowed"] is True

        # 6) 旧表零引用：实现不得读 probe_claim_rate / provider_workers 限速列
        src = inspect.getsource(acquire_probe_claim_slot)
        assert "probe_claim_rate" not in src
        assert "last_claim_at" not in src and "claim_count" not in src
        assert "grape_t_sandbox_worker_jobs" in src
        _ = j2
    finally:
        _purge_jobs(pid)


def test_claim_writes_claimed_at_in_same_update():
    """claim 必须同时写 claim_credential_id 与 claimed_at（限速派生的事实来源）。"""
    from src.domains.mgmt.public import claim_sandbox_probe_job
    src = inspect.getsource(claim_sandbox_probe_job)
    assert "claim_credential_id=?, claimed_at=?" in src


# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_worker_job_retry_dlq.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

PID = "dlq-prov"


def _now(offset: float = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()


@pytest.fixture()
def _setup():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID, "dlq", "devbox", "", "", "{}", 1, 10, "dlq", 0, "valid"))
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID,))


def _job(job_id: str) -> dict:
    return mg.get_sandbox_worker_job(job_id) or {}


def _claim():
    return mg.claim_sandbox_probe_job([PID], worker_name="w-dlq", credential_id=9)


def _report(job_id: str, status: str = "failed", **kw):
    return mg.report_sandbox_probe_job(
        job_id, worker_name="w-dlq", credential_id=9, status=status, **kw)


def _ready(job_id: str) -> None:
    """把退避到期时间拨到过去（模拟时间前进），让 job 可再次 claim。"""
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET next_attempt_at=? WHERE id=?",
                  (_now(-1), job_id))


def test_failed_report_schedules_backoff_retry(_setup):
    job_id = mg.enqueue_sandbox_worker_job(PID, "health", "tester")
    jobs = _claim()
    assert jobs and jobs[0]["job_id"] == job_id and jobs[0]["attempt"] == 1

    out = _report(job_id, "failed", error="transient boom")
    assert out["status"] == "queued" and out["retryable"] is True
    assert out["attempts"] == 1
    row = _job(job_id)
    assert row["status"] == "queued"
    assert row["next_attempt_at"], "失败必须写退避到期时间"
    assert row["error"].startswith("transient boom")
    # 退避未到期：不投递（不是丢单）
    assert _claim() == []
    # 到期后可再次 claim，attempt 递增
    _ready(job_id)
    jobs2 = _claim()
    assert jobs2 and jobs2[0]["job_id"] == job_id and jobs2[0]["attempt"] == 2


def test_retry_exhaustion_moves_to_dead_letter(_setup):
    job_id = mg.enqueue_sandbox_worker_job(PID, "health", "tester")
    for expected_attempt in range(1, 6):
        jobs = _claim()
        assert jobs and jobs[0]["job_id"] == job_id, f"attempt {expected_attempt} 未取到"
        assert jobs[0]["attempt"] == expected_attempt
        out = _report(job_id, "failed", error=f"boom-{expected_attempt}")
        if expected_attempt < 5:
            assert out["status"] == "queued"
            _ready(job_id)
        else:
            assert out["status"] == "dead_letter", "超 max_attempts 必须进 DLQ"
    row = _job(job_id)
    assert row["status"] == "dead_letter"
    assert row["dead_letter"] is True and row["dead_letter_at"]
    # 超限后不再被 claim（不会空转）
    assert _claim() == []


def test_duplicate_report_is_idempotent_and_does_not_double_count(_setup):
    job_id = mg.enqueue_sandbox_worker_job(PID, "health", "tester")
    assert _claim()
    first = _report(job_id, "failed", error="once")
    assert first["status"] == "queued"
    second = _report(job_id, "failed", error="twice")
    assert second.get("idempotent") or second.get("ignored"), \
        "重复回报必须是幂等/忽略（不推进状态机）"
    row = _job(job_id)
    assert row["attempts"] == 1, "重复回报不得重复计数"
    assert row["status"] == "queued"


def test_dead_letter_list_and_redrive_makes_job_claimable(_setup):
    job_id = mg.enqueue_sandbox_worker_job(PID, "health", "tester")
    for _ in range(5):
        assert _claim()
        _report(job_id, "failed", error="boom")
        _ready(job_id)
    assert _job(job_id)["status"] == "dead_letter"

    listed = mg.list_dead_letter_sandbox_worker_jobs(PID)
    assert [x["job_id"] for x in listed] == [job_id]
    assert listed[0]["attempts"] == 5

    out = mg.redrive_sandbox_worker_job(job_id, operator="ops")
    assert out["redriven"] is True and out["status"] == "queued"
    row = _job(job_id)
    assert row["attempts"] == 0 and row["next_attempt_at"] == ""
    assert row["dead_letter"] is False
    jobs = _claim()
    assert jobs and jobs[0]["job_id"] == job_id and jobs[0]["attempt"] == 1


def test_redrive_rejects_running_job(_setup):
    job_id = mg.enqueue_sandbox_worker_job(PID, "health", "tester")
    assert _claim()
    out = mg.redrive_sandbox_worker_job(job_id, operator="ops")
    assert out["redriven"] is False
    assert "not redrivable" in (out.get("error") or "")

# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_worker_job_admin_api.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

PID_ADMINAPI = "jobapi-prov"


NOW = datetime.now(timezone.utc).isoformat()


def _admin():
    return {"id": 9, "username": "console-admin"}


@pytest.fixture()
def _seed():
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID_ADMINAPI,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID_ADMINAPI,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (PID_ADMINAPI, "jobapi", "devbox", "", "", "{}", 1, 10, "jobapi", 0))
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID_ADMINAPI,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID_ADMINAPI,))


def _insert(job_id: str, status: str = "dead_letter", attempt: int = 5) -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, template_ref, status, created_by, "
                  "created_at, updated_at, executor, job_type, attempt, error, dead_letter_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (job_id, PID_ADMINAPI, "", "", status, "admin", NOW, NOW, "worker",
                   "health", attempt, "boom", NOW if status == "dead_letter" else ""))


def test_async_job_query_endpoint_returns_backoff_and_dlq_fields(_seed):
    from src.domains.mgmt.admin.global_workers_routes import admin_get_worker_job
    _insert("jobapi-dlq-1", "dead_letter", 5)
    out = admin_get_worker_job(PID_ADMINAPI, "jobapi-dlq-1", admin=_admin())
    assert out["status"] == "dead_letter" and out["executor"] == "worker"
    assert out["dead_letter"] is True and out["dead_letter_at"]
    assert out["attempts"] == 5 and out["max_attempts"] == 5
    assert "next_attempt_at" in out and out["error"] == "boom"


def test_async_job_query_rejects_wrong_provider(_seed):
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import admin_get_worker_job
    _insert("jobapi-dlq-2")
    with pytest.raises(HTTPException) as ei:
        admin_get_worker_job("other-provider", "jobapi-dlq-2", admin=_admin())
    assert ei.value.status_code == 404


def test_dead_letter_list_and_redrive_endpoints(_seed):
    from src.domains.mgmt.admin.global_workers_routes import (
        admin_list_dead_letter_jobs,
        admin_redrive_job,
    )
    _insert("jobapi-dlq-3")
    listed = admin_list_dead_letter_jobs(PID_ADMINAPI, limit=10, admin=_admin())
    assert listed["count"] == 1 and listed["executor"] == "worker"
    assert listed["jobs"][0]["job_id"] == "jobapi-dlq-3"
    out = admin_redrive_job("jobapi-dlq-3", admin=_admin())
    assert out["redriven"] is True and out["status"] == "queued"


def test_redrive_endpoint_conflicts_on_running_job(_seed):
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import admin_redrive_job
    _insert("jobapi-run-1", "running", 1)
    with pytest.raises(HTTPException) as ei:
        admin_redrive_job("jobapi-run-1", admin=_admin())
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "JOB_NOT_REDRIVABLE"


def test_worker_job_metrics_are_registered(_seed):
    pytest.importorskip("prometheus_client")
    from src.domains.mgmt.public import (
        _JOB_CLAIM_HIST,
        _JOB_DLQ_COUNTER,
        _JOB_DURATION_HIST,
        _JOB_QUEUE_GAUGE,
        _JOB_RETRY_COUNTER,
        _bump_job_dead_letter_metric,
        _bump_job_retry_metric,
        _record_worker_job_claim,
        _record_worker_job_duration,
        _worker_job_extra_metric,
        refresh_worker_job_queue_gauge,
    )
    assert _worker_job_extra_metric(_JOB_QUEUE_GAUGE, "gauge") is not None
    assert _worker_job_extra_metric(_JOB_CLAIM_HIST, "histogram") is not None
    assert _worker_job_extra_metric(_JOB_DURATION_HIST, "histogram") is not None
    assert _worker_job_extra_metric(_JOB_RETRY_COUNTER, "counter") is not None
    assert _worker_job_extra_metric(_JOB_DLQ_COUNTER, "counter") is not None
    # 埋点调用不得抛（任务主流程不依赖指标）
    refresh_worker_job_queue_gauge()
    _record_worker_job_claim(0.01)
    _record_worker_job_duration("missing-job", "health", "succeeded")
    _bump_job_retry_metric("health")
    _bump_job_dead_letter_metric("health")


def test_scan_job_counts_are_exposed_by_scan_job_api(_seed):
    """scan job 与 API 同口径（added/disabled/updated），executor 标注 worker。"""
    from src.domains.mgmt.admin.global_workers_routes import admin_get_scan_job
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs "
                  "WHERE provider_id=? AND job_type='scan'", (PID_ADMINAPI,))
        c.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                  "(id, provider_id, template_db_id, status, job_type, scan_total, scan_done, "
                  "scan_failed, scan_added, scan_disabled, scan_updated, error, created_by, "
                  "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("jobapi-scan-1", PID_ADMINAPI, "", "succeeded", "scan", 3, 2, 0, 1, 1, 1, "",
                   "admin", NOW, NOW))
    out = admin_get_scan_job(PID_ADMINAPI, "jobapi-scan-1", admin=_admin())
    assert out["added"] == 1 and out["disabled"] == 1 and out["updated"] == 1
    assert out["executor"] == "worker"

# ----------------------------------------------------------------------------
# 合并自 tests/mgmt/test_worker_job_trace_id.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

PID_TRACE = "a13-trace-prov"


TRACE_RE = re.compile(r"^[0-9a-f]{32}$")


TRACEPARENT_RE = re.compile(
    r"^00-(?P<trace>[0-9a-f]{32})-(?P<span>[0-9a-f]{16})-(?P<flags>[0-9a-f]{2})$")


def _parse_traceparent(value: str) -> dict:
    m = TRACEPARENT_RE.match(str(value or ""))
    assert m, f"非法 traceparent: {value!r}"
    return m.groupdict()


def _hex(value: int, width: int) -> str:
    return format(value, "0%dx" % width)


def _seed_provider() -> None:
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID_TRACE,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID_TRACE,))
        c.execute("INSERT INTO grape_t_sandbox_provider_config "
                  "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                  "max_sandboxes, updated_by, runtime_credential_id, validation_status) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (PID_TRACE, "a13-trace", "devbox", "", "", "{}", 1, 10, "a13-trace", 0,
                   "valid"))


@pytest.fixture()
def _setup_trace():
    _seed_provider()
    yield
    with db_registry.cursor_for("mgmt", write=True) as c:
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (PID_TRACE,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (PID_TRACE,))


@pytest.fixture
def exported_spans(monkeypatch):
    """装一个只导到内存的 TracerProvider，并显式打开 OTel 开关（不连网）。"""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.delenv("RUNTIME_TOKEN", raising=False)
    monkeypatch.delenv("RUNTIME_SERVER_URL", raising=False)
    yield exporter
    exporter.clear()


def _payload_of(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT payload_json FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
    return json.loads((row[0] if row else "") or "{}")


def _result_of(job_id: str) -> dict:
    with db_registry.cursor_for("mgmt") as c:
        c.execute("SELECT result_json FROM grape_t_sandbox_worker_jobs WHERE id=?", (job_id,))
        row = c.fetchone()
    return json.loads((row[0] if row else "") or "{}")


def _only(spans, name: str):
    hits = [s for s in spans if s.name == name]
    assert len(hits) == 1, f"期望恰有 1 个 {name} span，实际 {[s.name for s in spans]}"
    return hits[0]


def test_enqueue_claim_report_spans_are_real_and_linked(exported_spans, _setup_trace):
    """三段 span 真实创建，属性正确，且 parent 链 enqueue → claim → report。"""
    job_id = mg.enqueue_sandbox_worker_job(
        PID_TRACE, "health", "tester", payload={"note": "keep-me"})
    payload = _payload_of(job_id)
    trace_id = str(payload.get("_trace_id") or "")
    assert TRACE_RE.match(trace_id), f"OTel 开启时 _trace_id 必须是 32 hex 真实 trace id: {trace_id}"
    assert payload.get("note") == "keep-me", "既有 payload 字段必须保留"

    enq = _only(exported_spans.get_finished_spans(), "worker_job.enqueue")
    assert enq.context.trace_id == int(trace_id, 16)
    assert enq.parent is None, "enqueue 是这条 trace 的根"
    assert enq.attributes.get("provider_id") == PID_TRACE
    assert enq.attributes.get("job_type") == "health"
    assert enq.attributes.get("job_id") == job_id
    assert enq.attributes.get("trace_id") == trace_id
    enq_tp = _parse_traceparent(payload["_traceparent"])
    assert enq_tp["trace"] == trace_id, "payload 的 traceparent 必须与 enqueue span 同一 trace"
    assert enq_tp["span"] == _hex(enq.context.span_id, 16)

    jobs = mg.claim_sandbox_probe_job([PID_TRACE], worker_name="worker:a13", credential_id=7)
    assert jobs and jobs[0]["job_id"] == job_id
    claim = _only(exported_spans.get_finished_spans(), "worker_job.claim")
    assert claim.context.trace_id == enq.context.trace_id
    assert claim.parent is not None and claim.parent.span_id == enq.context.span_id, \
        "claim span 必须是 enqueue span 的子"
    assert claim.attributes.get("provider_id") == PID_TRACE
    assert claim.attributes.get("job_type") == "health"
    assert claim.attributes.get("job_id") == job_id
    assert claim.attributes.get("trace_id") == trace_id
    # claim 返回给 Worker 的 payload：trace id 不变，traceparent 指向 claim span。
    claim_tp = _parse_traceparent(jobs[0]["payload"]["_traceparent"])
    assert claim_tp["trace"] == trace_id
    assert claim_tp["span"] == _hex(claim.context.span_id, 16)
    assert jobs[0]["payload"]["_trace_id"] == trace_id

    out = mg.report_sandbox_probe_job(
        job_id, worker_name="worker:a13", credential_id=7, status="succeeded",
        result={"healthy": True})
    assert out["status"] == "succeeded"
    rep = _only(exported_spans.get_finished_spans(), "worker_job.report")
    assert rep.context.trace_id == claim.context.trace_id
    assert rep.parent is not None and rep.parent.span_id == claim.context.span_id, \
        "report span 必须挂在 claim span 之下（payload traceparent 回写生效）"
    assert rep.attributes.get("provider_id") == PID_TRACE
    assert rep.attributes.get("job_type") == "health"
    assert rep.attributes.get("job_id") == job_id
    assert rep.attributes.get("trace_id") == trace_id
    assert rep.attributes.get("status") == "succeeded"
    assert _result_of(job_id).get("_trace_id") == trace_id, "job 行结果必须可回溯同一 trace id"


def test_traceparent_payload_roundtrip_keeps_same_trace_id(exported_spans, _setup_trace):
    """traceparent 在 payload 往返中只有 span_id 变化，trace_id 必须恒定。"""
    job_id = mg.enqueue_sandbox_worker_job(PID_TRACE, "health", "tester")
    enq_payload = _payload_of(job_id)
    enq_tp = _parse_traceparent(enq_payload["_traceparent"])

    _jobs = mg.claim_sandbox_probe_job([PID_TRACE], worker_name="worker:a13", credential_id=7)
    assert _jobs
    claim_payload = _jobs[0]["payload"]
    claim_tp = _parse_traceparent(claim_payload["_traceparent"])

    assert enq_tp["trace"] == claim_tp["trace"] == enq_payload["_trace_id"]
    assert enq_tp["span"] != claim_tp["span"], "claim 必须回写自己的 span_id（仍是同一 trace）"

    out = mg.report_sandbox_probe_job(
        job_id, worker_name="worker:a13", credential_id=7, status="succeeded",
        result={"healthy": True})
    assert out["status"] == "succeeded"
    assert _result_of(job_id)["_trace_id"] == enq_payload["_trace_id"]


def test_unconfigured_endpoint_is_noop_and_flow_still_works(monkeypatch, exported_spans, _setup_trace):
    """未配置端点：不创建 span、不写 traceparent，任务链路照常成功（fail-open）。"""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("RUNTIME_TOKEN", raising=False)
    monkeypatch.delenv("RUNTIME_SERVER_URL", raising=False)
    # no-op 路径不得为了埋点再读一次 payload（零额外 SQL）。
    monkeypatch.setattr(
        "src.domains.mgmt.public._worker_job_trace_context",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("OTel 未配置时 report 不应读 payload 恢复上下文")))

    job_id = mg.enqueue_sandbox_worker_job(
        PID_TRACE, "health", "tester", payload={"note": "keep-me"})
    payload = _payload_of(job_id)
    trace_id = str(payload.get("_trace_id") or "")
    assert len(trace_id) == 16 and all(ch in "0123456789abcdef" for ch in trace_id), \
        "no-op 时保留 16 hex 兜底 ID（日志仍可核对）"
    assert "_traceparent" not in payload, "未配置 OTel 时不得伪造 traceparent"

    jobs = mg.claim_sandbox_probe_job([PID_TRACE], worker_name="worker:a13", credential_id=7)
    assert jobs and jobs[0]["job_id"] == job_id
    assert jobs[0]["payload"].get("note") == "keep-me"
    out = mg.report_sandbox_probe_job(
        job_id, worker_name="worker:a13", credential_id=7, status="succeeded",
        result={"healthy": True})
    assert out["status"] == "succeeded"

    assert exported_spans.get_finished_spans() == (), \
        "未配置端点时 feature_span 必须是 no-op（不得产生待导出 span）"
    assert _result_of(job_id).get("_trace_id") == trace_id


def test_probe_enqueue_helper_embeds_real_trace_context(exported_spans, _setup_trace):
    """管理端 probe 入队走 _insert_probe_job_if_absent，也必须带 span/traceparent。"""
    from src.domains.mgmt.admin.global_workers_probe import _insert_probe_job_if_absent

    job_id = "a13-trace-probe-job"
    with db_registry.cursor_for("mgmt", write=True) as c:
        n = _insert_probe_job_if_absent(c, job_id, PID_TRACE, "tpl-a13", "tpl-ref",
                                        "admin", "2026-12-22T00:00:00+00:00", "worker")
    assert int(n) == 1
    payload = _payload_of(job_id)
    trace_id = str(payload.get("_trace_id") or "")
    assert TRACE_RE.match(trace_id)
    enq = _only(exported_spans.get_finished_spans(), "worker_job.enqueue")
    assert enq.context.trace_id == int(trace_id, 16)
    assert enq.attributes.get("job_type") == "probe"
    assert enq.attributes.get("job_id") == job_id
    assert _parse_traceparent(payload["_traceparent"])["trace"] == trace_id


def test_worker_job_profile_labels_are_captured(monkeypatch, _setup_trace):
    """Pyroscope 标签：feature_profile 收到 provider_id/job_type（不含高基数 job_id）。"""
    import src.kernel.profiling as profiling

    captured = {}

    def _fake_feature_profile(labels=None):
        captured.update(labels or {})
        return contextlib.nullcontext()

    monkeypatch.setattr(profiling, "feature_profile", _fake_feature_profile)
    with profiling.worker_job_profile("prov-a13", "health"):
        pass
    assert captured == {"feature": "worker_job", "operation": "execute",
                        "provider_id": "prov-a13", "job_type": "health"}, captured
    assert "job_id" not in captured, "job_id 是高基数标签，只能进 Trace 属性"


def test_profiling_unconfigured_is_noop(monkeypatch, _setup_trace):
    """未配置 Pyroscope 地址时 feature_profile 返回 nullcontext（零副作用）。"""
    import src.kernel.profiling as profiling

    monkeypatch.setattr(profiling, "_configured", False)
    monkeypatch.delenv("PYROSCOPE_SERVER_ADDRESS", raising=False)
    monkeypatch.delenv("GRAPE_PYROSCOPE_ENDPOINT", raising=False)
    assert profiling.profiling_enabled() is False
    ctx = profiling.feature_profile({"feature": "x"})
    assert isinstance(ctx, contextlib.nullcontext)
    with profiling.worker_job_profile("prov-a13", "health"):
        pass
