"""A13 行为级看护：Provider 凭据校验 / Worker job 指标必须真的进 /metrics。

为什么需要这个文件：``grape_provider_credential_check_total`` 曾在重构中删掉生产端
（``apply_result`` 全部出口不再上报），而仓库只有「调用 record_provider_check 不抛」的
单测——指标名注册着、collector 也装着，序列永远停在预置零样本，单测全绿。同类问题还有
「mgmt 自建 collector 与 kernel 同名注册冲突」导致 ``_bump_*`` 静默 no-op。

因此这里一律**构造真实业务调用**（apply_result / 入队 / claim / 回执 / 抓取刷新），
再从 ``/metrics`` 文本里按 platform/result/reason 精确匹配序列并断言增量；
队列/租约 gauge 一律与 DB 现算值比对，且经真实抓取钩子刷新，不 mock 快照函数。
"""
from __future__ import annotations

import base64
import os
import re
import uuid
from datetime import datetime, timezone

import pytest

os.environ.setdefault("GRAPE_DB_ENCRYPTION_KEY",
                      base64.urlsafe_b64encode(bytes(range(32))).decode())

from src.kernel.session_manager import db, db_lock  # noqa: E402

pytest.importorskip("prometheus_client")

_SERIES = re.compile(r'(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)\{(?P<labels>[^}]*)\} '
                     r'(?P<value>[-+0-9.eE]+)')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _metrics_text() -> str:
    from prometheus_client import generate_latest

    from src.domains.insight import observability

    return generate_latest(observability.registry).decode()


def _series(text: str, name: str, **labels) -> float:
    """按 name + label 子集取序列值（标签顺序无关，缺序列按 0）。"""
    for line in text.splitlines():
        m = _SERIES.match(line)
        if not m or m.group("name") != name:
            continue
        got = dict(re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"',
                              m.group("labels")))
        if all(got.get(k) == v for k, v in labels.items()):
            return float(m.group("value"))
    return 0.0


def _refresh_gauges() -> None:
    """走真实抓取钩子（on_metrics_scrape → collect_sandbox_worker_job_metrics）。"""
    from src.domains.insight.observability import worker_jobs

    worker_jobs.collect_sandbox_worker_job_metrics()


def _mk_provider(*, platform: str = "devbox", validation_status: str = "pending",
                 endpoint: str = "https://a13.example", api_key_enc: str = "enc:a13"):
    pid = f"a13-{uuid.uuid4().hex[:12]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, owner_name, credential_uid) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"a13cred-{uuid.uuid4().hex[:8]}", "sandbox",
             platform, "active", "a13-owner", str(uuid.uuid4())))
        cid = int(c.lastrowid)
        now = _now()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "a13-provider", platform, endpoint, api_key_enc, "{}", 1, 10, cid,
             str(uuid.uuid4()), "review", now, now, "a13", validation_status, "", ""))
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) "
            "VALUES (?,?,?,?,?)", (pid, cid, "primary", "a13", now))
        db.commit()
    return pid, cid


def _cleanup(pid: str, cid: int) -> None:
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
        c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        c.execute("DELETE FROM audit_logs WHERE detail LIKE ?", (f"%{pid}%",))
        db.commit()


@pytest.fixture()
def env():
    pid, cid = _mk_provider()
    try:
        yield {"pid": pid, "cid": cid}
    finally:
        _cleanup(pid, cid)


# ── 1. Provider 凭据校验：apply_result 全部出口都要上报 ───────────────────

def test_apply_result_ok_emits_ok_series(env):
    from src.domains.mgmt import provider_validation as pv

    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="devbox", result="ok", reason="ok")
    out = pv.apply_result(env["pid"], ok=True, source="worker")
    assert out["applied"] is True and out["status"] == "valid", out
    text = _metrics_text()
    assert _series(text, "grape_provider_credential_check_total",
                   platform="devbox", result="ok", reason="ok") == before + 1


def test_apply_result_invalid_normalizes_reason(env):
    from src.domains.mgmt import provider_validation as pv

    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="devbox", result="fail", reason="auth_rejected")
    out = pv.apply_result(env["pid"], ok=False, error="401 Unauthorized", source="worker")
    assert out["status"] == "invalid", out
    text = _metrics_text()
    assert _series(text, "grape_provider_credential_check_total", platform="devbox",
                   result="fail", reason="auth_rejected") == before + 1
    assert "401 Unauthorized" not in text, "错误原文不得进指标标签"


def test_apply_result_not_found_emits_unknown_platform(env):
    from src.domains.mgmt import provider_validation as pv

    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="unknown", result="fail", reason="not_found")
    out = pv.apply_result(f"gone-{uuid.uuid4().hex[:8]}", ok=True)
    assert out["applied"] is False and out["error"] == "provider not found"
    assert _series(_metrics_text(), "grape_provider_credential_check_total",
                   platform="unknown", result="fail", reason="not_found") == before + 1


def test_apply_result_idempotent_branch(env):
    from src.domains.mgmt import provider_validation as pv

    pv.apply_result(env["pid"], ok=True, source="worker")
    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="devbox", result="ok", reason="idempotent")
    out = pv.apply_result(env["pid"], ok=True, source="worker")
    assert out.get("idempotent") is True and out["applied"] is False, out
    assert _series(_metrics_text(), "grape_provider_credential_check_total",
                   platform="devbox", result="ok", reason="idempotent") == before + 1


def test_apply_result_config_changed_branch(env):
    from src.domains.mgmt import provider_validation as pv

    old_fp = pv.config_fingerprint(env["pid"])
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET api_key_enc=? WHERE id=?",
                  ("enc:rotated", env["pid"]))
        db.commit()
    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="devbox", result="fail", reason="config_changed")
    out = pv.apply_result(env["pid"], ok=True, fingerprint=old_fp, source="worker")
    assert out.get("reason") == "config_changed" and out["applied"] is False, out
    assert _series(_metrics_text(), "grape_provider_credential_check_total",
                   platform="devbox", result="fail", reason="config_changed") == before + 1


def test_apply_result_stale_invalid_branch(env):
    from src.domains.mgmt import provider_validation as pv

    pv.apply_result(env["pid"], ok=True, source="worker")  # → valid
    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="devbox", result="fail", reason="stale_result")
    out = pv.apply_result(env["pid"], ok=False, error="late timeout", source="worker")
    assert out.get("stale") is True and out["status"] == "valid", out
    assert _series(_metrics_text(), "grape_provider_credential_check_total",
                   platform="devbox", result="fail", reason="stale_result") == before + 1


def test_apply_result_empty_provider_id_branch():
    from src.domains.mgmt import provider_validation as pv

    before = _series(_metrics_text(), "grape_provider_credential_check_total",
                     platform="unknown", result="fail", reason="other")
    out = pv.apply_result("", ok=True)
    assert out["error"] == "provider_id required"
    assert _series(_metrics_text(), "grape_provider_credential_check_total",
                   platform="unknown", result="fail", reason="other") == before + 1


# ── 2. Worker job 指标：注册唯一 + 真实业务链路递增（不 mock 快照）──────────

_METRIC_NAMES = (
    "grape_sandbox_worker_jobs_total",
    "grape_sandbox_worker_jobs_queued",
    "grape_sandbox_worker_job_claim_seconds",
    "grape_sandbox_worker_job_duration_seconds",
    "grape_sandbox_worker_jobs_lease_expired",
    "grape_sandbox_job_retries_total",
    "grape_sandbox_job_dead_letter_total",
    "grape_provider_credential_check_total",
)


def test_no_duplicate_metric_registration():
    """同名序列只能有一份 collector（重复注册会让调用点静默 no-op / /metrics 500）。"""
    from src.domains.insight import observability

    text = _metrics_text()
    reg = observability.registry
    for name in _METRIC_NAMES:
        assert text.count("# TYPE " + name + " ") == 1, name
        n_col = sum(1 for names in reg._collector_to_names.values() if name in names)
        assert n_col == 1, f"{name} collectors={n_col}"


def test_scan_job_full_flow_feeds_metrics(env):
    """真实 enqueue → claim → report，断言 /metrics 计数 >0 且 gauge 与 DB 一致。"""
    from src.domains.mgmt import public as mg

    pid, cid = env["pid"], env["cid"]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='valid' "
                  "WHERE id=?", (pid,))
        db.commit()

    text = _metrics_text()
    enq0 = _series(text, "grape_sandbox_worker_jobs_total",
                   job_type="scan", status="enqueued")
    clm0 = _series(text, "grape_sandbox_worker_jobs_total",
                   job_type="scan", status="claimed")
    ok0 = _series(text, "grape_sandbox_worker_jobs_total",
                  job_type="scan", status="succeeded")
    claim_hist0 = _series(text, "grape_sandbox_worker_job_claim_seconds_count",
                          job_type="claim")

    mg.enqueue_sandbox_worker_job(pid, "scan", created_by="a13",
                                  claim_credential_id=cid)
    text = _metrics_text()
    assert _series(text, "grape_sandbox_worker_jobs_total",
                   job_type="scan", status="enqueued") > enq0

    # queued gauge 必须等于 DB 现算值（抓取侧刷新，不是常数）
    _refresh_gauges()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE status='queued' AND job_type='scan'")
        queued_db = int((c.fetchone() or [0])[0] or 0)
    assert _series(_metrics_text(), "grape_sandbox_worker_jobs_queued",
                   job_type="scan") == queued_db > 0

    jobs = mg.claim_sandbox_probe_job([pid], worker_name="a13-worker",
                                      worker_version="h-1", credential_id=cid,
                                      capabilities=["scan"], limit=1)
    assert jobs and jobs[0]["job_type"] == "scan", jobs
    text = _metrics_text()
    assert _series(text, "grape_sandbox_worker_jobs_total",
                   job_type="scan", status="claimed") > clm0
    assert _series(text, "grape_sandbox_worker_job_claim_seconds_count",
                   job_type="claim") > claim_hist0

    out = mg.report_sandbox_probe_job(jobs[0]["job_id"], worker_name="a13-worker",
                                      credential_id=cid, status="succeeded",
                                      result={"templates": []})
    assert out.get("status") == "succeeded", out
    text = _metrics_text()
    assert _series(text, "grape_sandbox_worker_jobs_total",
                   job_type="scan", status="succeeded") > ok0
    assert _series(text, "grape_sandbox_worker_job_duration_seconds_count",
                   job_type="scan", status="succeeded") > 0

    # 队列排空后 gauge 必须归零（不能停在旧深度）
    _refresh_gauges()
    assert _series(_metrics_text(), "grape_sandbox_worker_jobs_queued",
                   job_type="scan") == 0


def test_lease_expired_gauge_tracks_db(env):
    """过期租约 gauge = DB 现算（抓取时刷新），不是常数 0。"""
    from src.domains.mgmt import public as mg

    pid, cid = env["pid"], env["cid"]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='valid' "
                  "WHERE id=?", (pid,))
        db.commit()
    mg.enqueue_sandbox_worker_job(pid, "probe", created_by="a13",
                                  claim_credential_id=cid,
                                  payload={"sandbox_id": "sb-a13"})
    jobs = mg.claim_sandbox_probe_job([pid], worker_name="a13-worker",
                                      worker_version="h-1", credential_id=cid,
                                      capabilities=["probe"], limit=1)
    assert jobs, "probe job 未被 claim"
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", jobs[0]["job_id"]))
        db.commit()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_worker_jobs "
                  "WHERE status='running' AND lease_until<>'' AND lease_until < ?",
                  (_now(),))
        expired_db = int((c.fetchone() or [0])[0] or 0)
    _refresh_gauges()
    assert _series(_metrics_text(), "grape_sandbox_worker_jobs_lease_expired",
                   job_type="probe") == expired_db > 0


def test_retry_and_dead_letter_counters_increment(env):
    from src.domains.mgmt import public as mg

    text = _metrics_text()
    r0 = _series(text, "grape_sandbox_job_retries_total", job_type="probe")
    d0 = _series(text, "grape_sandbox_job_dead_letter_total", job_type="probe")
    mg._bump_job_retry_metric("probe")
    mg._bump_job_dead_letter_metric("probe")
    text = _metrics_text()
    assert _series(text, "grape_sandbox_job_retries_total", job_type="probe") == r0 + 1
    assert _series(text, "grape_sandbox_job_dead_letter_total",
                   job_type="probe") == d0 + 1


def test_failed_report_observes_duration_and_status(env):
    """失败终态必须计入 jobs_total{status=...} 与 duration{status=...}。"""
    from src.domains.mgmt import public as mg

    pid, cid = env["pid"], env["cid"]
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET validation_status='valid' "
                  "WHERE id=?", (pid,))
        db.commit()
    mg.enqueue_sandbox_worker_job(pid, "probe", created_by="a13",
                                  claim_credential_id=cid,
                                  payload={"sandbox_id": "sb-fail"})
    jobs = mg.claim_sandbox_probe_job([pid], worker_name="a13-worker",
                                      worker_version="h-1", credential_id=cid,
                                      capabilities=["probe"], limit=1)
    assert jobs
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_worker_jobs SET attempt=?, max_attempts=? "
                  "WHERE id=?", (5, 5, jobs[0]["job_id"]))
        db.commit()
    text = _metrics_text()
    f0 = _series(text, "grape_sandbox_worker_jobs_total",
                 job_type="probe", status="failed")
    dl0 = _series(text, "grape_sandbox_worker_jobs_total",
                  job_type="probe", status="dead_letter")
    d0 = _series(text, "grape_sandbox_worker_job_duration_seconds_count",
                 job_type="probe", status="failed")
    ddl0 = _series(text, "grape_sandbox_worker_job_duration_seconds_count",
                   job_type="probe", status="dead_letter")
    out = mg.report_sandbox_probe_job(jobs[0]["job_id"], worker_name="a13-worker",
                                      credential_id=cid, status="failed",
                                      error="probe failed")
    final = str(out.get("status") or "")
    assert final in ("failed", "dead_letter"), out
    text = _metrics_text()
    if final == "failed":
        assert _series(text, "grape_sandbox_worker_jobs_total",
                       job_type="probe", status="failed") == f0 + 1
        assert _series(text, "grape_sandbox_worker_job_duration_seconds_count",
                       job_type="probe", status="failed") > d0
    else:
        assert _series(text, "grape_sandbox_worker_jobs_total",
                       job_type="probe", status="dead_letter") == dl0 + 1
        assert _series(text, "grape_sandbox_worker_job_duration_seconds_count",
                       job_type="probe", status="dead_letter") > ddl0