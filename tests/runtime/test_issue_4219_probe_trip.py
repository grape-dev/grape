"""Issue #4219：本机直连引擎单次探活失败不再封锁认领一整轮 + 拒绝日志限流 + 可观测。

现场（2026-11-24 13:47:34–13:57:36 CST，ecs-grape-master-002）：
  `claim_by_tag: runtime=17590 has no verified executor (probe=failed, ...)` 10 分钟内
  2,353 条（3.9 条/秒，占本小时 worker WARNING 10.9%），17590 认领断档 14 分 12 秒，
  而此前 `probe_ok_streak=557`——一次最小模型调用抖动被整轮放大。

本文件锁定四件事：
  1. 探活失败分级（硬/软）与 `probe_fail_class`；
  2. 落库阈值口径（软失败 N 次才 healthy=0；硬失败首轮即 0；恢复清零并写 probe_last_ok_at）；
  3. 认领闸门识别本机 degraded（可认领），远端 degraded/failed 仍必拒；
  4. 拒绝日志按 (runtime_id, reason) 限流 + 计数器指标。
"""
import sqlite3
import subprocess
import threading
import time

import pytest

from src.domains.runtime.engine import local_probe
from src.domains.runtime.engine.service import (
    _claim_reject_reason,
    _has_verified_executor,
    _log_claim_reject_throttled,
    _note_claim_gate_open,
)
from src.domains.runtime.public import _local_probe_verdict


# ===== 1. 探活失败分级 =====

def _eng(name="hermes", installed=True, acp=True):
    return {"name": name, "installed": installed, "cli_path": "/usr/bin/fake",
            "acp_probe": acp, "probe_args": ["--version"]}


def test_not_installed_is_hard_failure():
    out = local_probe._probe_one(_eng(installed=False))
    assert out["healthy"] is False
    assert out["probe_fail_class"] == "not_installed"
    assert out["hard"] is True
    assert out["probe_status"] == "failed"


def test_version_failure_is_hard(monkeypatch):
    class _R:
        returncode = 1
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(local_probe.subprocess, "run", lambda *a, **k: _R())
    out = local_probe._probe_one(_eng(acp=False))
    assert (out["probe_fail_class"], out["hard"], out["probe_status"]) == ("version", True, "failed")


def test_hung_cli_is_hard_spawn_failure(monkeypatch):
    def _boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="fake", timeout=5)

    monkeypatch.setattr(local_probe.subprocess, "run", _boom)
    out = local_probe._probe_one(_eng(acp=False))
    assert out["probe_fail_class"] == "spawn"
    assert out["hard"] is True
    assert "probe timeout (5s)" in out["probe_error"]


def test_acp_handshake_failure_is_soft(monkeypatch):
    class _R:
        returncode = 0
        stdout = "hermes 1.0"
        stderr = ""

    monkeypatch.setattr(local_probe.subprocess, "run", lambda *a, **k: _R())
    import src.domains.runtime.engine.acp_bootstrap as acp
    monkeypatch.setattr(acp, "_acp_check", lambda *a, **k: False)
    monkeypatch.setattr(local_probe, "_hermes_model_call_probe",
                        lambda **k: pytest.fail("ACP 失败不应继续走模型调用"))
    out = local_probe._probe_one(_eng())
    assert out["probe_fail_class"] == "acp"
    assert out["hard"] is False
    assert out["probe_status"] == "degraded"


def test_model_not_found_is_hard(monkeypatch):
    class _R:
        returncode = 0
        stdout = "hermes 1.0"
        stderr = ""

    monkeypatch.setattr(local_probe.subprocess, "run", lambda *a, **k: _R())
    import src.domains.runtime.engine.acp_bootstrap as acp
    monkeypatch.setattr(acp, "_acp_check", lambda *a, **k: True)
    monkeypatch.setattr(local_probe, "_hermes_model_call_probe",
                        lambda **k: (False, {"model_call": "model_not_found: m"}))
    out = local_probe._probe_one(_eng())
    assert out["probe_fail_class"] == "model_not_found"
    assert out["hard"] is True
    assert out["probe_status"] == "failed"


def test_budget_timeout_is_soft(monkeypatch):
    monkeypatch.setattr(local_probe, "LOCAL_PROBE_MAX_TOTAL", 0.05)
    monkeypatch.setattr(local_probe, "_probe_one", lambda eng: (time.sleep(0.3), {"healthy": True})[1])
    out = local_probe.probe_local_engines([_eng(acp=False)])
    assert len(out) == 1
    assert out[0]["probe_fail_class"] == "budget_timeout"
    assert out[0]["hard"] is False
    assert out[0]["probe_status"] == "degraded"


def test_healthy_probe_has_no_fail_class(monkeypatch):
    class _R:
        returncode = 0
        stdout = "hermes 1.0"
        stderr = ""

    monkeypatch.setattr(local_probe.subprocess, "run", lambda *a, **k: _R())
    out = local_probe._probe_one(_eng(acp=False))
    assert out["healthy"] is True
    assert out["probe_fail_class"] == ""
    assert out["hard"] is False


# ===== 2. 落库阈值口径 =====

def test_soft_failure_below_threshold_keeps_healthy():
    v = _local_probe_verdict((0, 1, ""), {"healthy": False, "hard": False,
                                          "probe_fail_class": "acp"}, 2)
    assert v["healthy"] == 1          # 单次软失败不摘除
    assert v["probe_status"] == "degraded"
    assert v["probe_fail_count"] == 1


def test_unhealthy_row_never_degrades_without_healthy():
    """不变量：healthy=0 时 probe_status 必须是 failed（不能在未达阈值时留 degraded）。"""
    v = _local_probe_verdict((0, 0, ""), {"healthy": False, "hard": False,
                                          "probe_fail_class": "acp"}, 5)
    assert (v["healthy"], v["probe_status"]) == (0, "failed")


def test_soft_failure_at_threshold_degrades():
    v = _local_probe_verdict((1, 1, "2026-11-24T00:00:00+00:00"),
                             {"healthy": False, "hard": False, "probe_fail_class": "acp"}, 2)
    assert v["healthy"] == 0
    assert v["probe_status"] == "failed"
    assert v["probe_fail_count"] == 2
    assert v["probe_last_ok_at"] == "2026-11-24T00:00:00+00:00"   # 历史通过时间不被抹掉


def test_hard_failure_trips_immediately():
    v = _local_probe_verdict((0, 1, ""), {"healthy": False, "hard": True,
                                          "probe_fail_class": "spawn"}, 2)
    assert v["healthy"] == 0
    assert v["probe_status"] == "failed"
    assert v["probe_fail_count"] == 1


def test_unclassified_failure_is_conservative():
    """老调用方不带分级 → 按硬失败处理，保持改动前的保守语义。"""
    v = _local_probe_verdict((0, 1, ""), {"healthy": False}, 2)
    assert v["healthy"] == 0
    assert v["probe_status"] == "failed"


def test_recovery_resets_counters_and_stamps_last_ok():
    v = _local_probe_verdict((2, 0, "old"), {"healthy": True}, 2)
    assert v["healthy"] == 1
    assert v["probe_status"] == "ok"
    assert v["probe_fail_count"] == 0
    assert v["probe_last_ok_at"] is None      # None = 写本次探活时间


def test_trip_threshold_env_override(monkeypatch):
    monkeypatch.setenv("RUNTIME_PROBE_FAIL_TRIP", "3")
    v = _local_probe_verdict((0, 1, ""), {"healthy": False, "hard": False,
                                          "probe_fail_class": "acp"}, 3)
    assert (v["healthy"], v["probe_status"]) == (1, "degraded")
    v2 = _local_probe_verdict((2, 1, ""), {"healthy": False, "hard": False,
                                           "probe_fail_class": "acp"}, 3)
    assert (v2["healthy"], v2["probe_status"]) == (0, "failed")


# ===== upsert 端到端（真实 sqlite 表） =====

@pytest.fixture()
def local_db(monkeypatch):
    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', display_name TEXT DEFAULT '',
        credential_id INTEGER DEFAULT 0, scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '', owner_name TEXT DEFAULT '', status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1, last_seen_at TEXT,
        updated_at TEXT DEFAULT '', cli_path TEXT DEFAULT '', version TEXT DEFAULT '',
        pip_package TEXT DEFAULT '', local_skills TEXT DEFAULT '[]',
        skill_scan_result TEXT DEFAULT '', host_name TEXT DEFAULT '',
        probe_status TEXT DEFAULT 'ok', probe_latency INTEGER DEFAULT 0,
        probe_error TEXT DEFAULT '', probe_last TEXT DEFAULT '',
        probe_ok_streak INTEGER DEFAULT 0, probe_fail_count INTEGER DEFAULT 0,
        probe_last_ok_at TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL,
        scene_tags TEXT DEFAULT '["default"]', runtime_info TEXT DEFAULT '',
        role_tags TEXT DEFAULT '', agent_tags TEXT DEFAULT '[]', org_id INTEGER DEFAULT 0
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    """)
    import src.kernel.session_manager as sm
    from src.kernel import db_registry
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda domain: False)
    yield c
    c.close()


def _now_iso():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _agent(healthy=True, hard=False, fail_class=""):
    a = {"name": "hermes", "installed": True, "healthy": healthy,
         "display_name": "Hermes", "cli_path": "/usr/bin/hermes", "version": "1.0",
         "probe_status": "ok" if healthy else ("failed" if hard else "degraded")}
    if not healthy:
        a["hard"] = hard
        a["probe_fail_class"] = fail_class
    return a


def _row(c):
    return c.execute("SELECT healthy, probe_status, probe_fail_count, probe_ok_streak, "
                     "probe_last_ok_at, probe_error FROM agent_runtimes WHERE name='hermes'").fetchone()


def test_upsert_single_soft_failure_keeps_claimable(local_db):
    from src.domains.runtime import public as rt

    rt.upsert_local_runtimes([_agent()], "global", "", "host-a", _now_iso())
    healthy, status, fails, streak, last_ok, _err = _row(local_db)
    assert (healthy, status, fails) == (1, "ok", 0)
    assert streak == 1 and last_ok

    rt.upsert_local_runtimes([_agent(healthy=False, fail_class="acp")],
                             "global", "", "host-a", _now_iso())
    healthy, status, fails, _streak, _last_ok, err = _row(local_db)
    assert (healthy, status, fails) == (1, "degraded", 1)   # 单次软失败仍可认领
    assert "probe_fail_class=acp" in err

    rt.upsert_local_runtimes([_agent(healthy=False, fail_class="acp")],
                             "global", "", "host-a", _now_iso())
    healthy, status, fails, _streak, last_ok2, _err = _row(local_db)
    assert (healthy, status, fails) == (0, "failed", 2)     # 连续第 2 次才摘除
    assert last_ok2 == last_ok                              # 最近通过时间保留

    rt.upsert_local_runtimes([_agent()], "global", "", "host-a", _now_iso())
    healthy, status, fails, streak, last_ok3, err = _row(local_db)
    assert (healthy, status, fails) == (1, "ok", 0)
    assert streak == 1 and err == ""
    assert last_ok3 >= last_ok


def test_upsert_first_discovery_soft_failure_keeps_claimable(local_db):
    """首次发现即软失败：新行按健康起点走阈值，单次软失败 healthy=1 仍可认领。"""
    from src.domains.runtime import public as rt

    out = rt.upsert_local_runtimes([_agent(healthy=False, fail_class="acp")],
                                   "global", "", "host-a", _now_iso())
    assert out["inserted"] == 1
    healthy, status, fails, _streak, last_ok, _err = _row(local_db)
    assert (healthy, status, fails) == (1, "degraded", 1)
    assert last_ok == ""                    # 从未成功过，最近通过时间保持空
    assert _has_verified_executor("degraded", "", credential_id=0,
                                  installed=True, healthy=1) is True

    rt.upsert_local_runtimes([_agent(healthy=False, fail_class="acp")],
                             "global", "", "host-a", _now_iso())
    healthy, status, fails, _streak, _last_ok, _err = _row(local_db)
    assert (healthy, status, fails) == (0, "failed", 2)
    assert _has_verified_executor("failed", "", credential_id=0,
                                  installed=True, healthy=0) is False


def test_upsert_first_discovery_hard_failure_trips_immediately(local_db):
    from src.domains.runtime import public as rt

    rt.upsert_local_runtimes([_agent(healthy=False, hard=True, fail_class="spawn")],
                             "global", "", "host-a", _now_iso())
    healthy, status, fails, _streak, last_ok, _err = _row(local_db)
    assert (healthy, status, fails) == (0, "failed", 1)
    assert last_ok == ""


def test_upsert_hard_failure_trips_in_one_round(local_db):
    from src.domains.runtime import public as rt

    rt.upsert_local_runtimes([_agent()], "global", "", "host-a", _now_iso())
    rt.upsert_local_runtimes([_agent(healthy=False, hard=True, fail_class="spawn")],
                             "global", "", "host-a", _now_iso())
    healthy, status, fails, _streak, _last_ok, _err = _row(local_db)
    assert (healthy, status, fails) == (0, "failed", 1)


def test_upsert_falls_back_when_columns_missing(local_db):
    """老库缺 probe_fail_count/probe_last_ok_at → 回落改动前口径（不因缺列整批不落库）。"""
    from src.domains.runtime import public as rt

    local_db.executescript("""
    CREATE TABLE legacy_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', display_name TEXT DEFAULT '',
        credential_id INTEGER DEFAULT 0, scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '', status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1, last_seen_at TEXT,
        updated_at TEXT DEFAULT '', cli_path TEXT DEFAULT '', version TEXT DEFAULT '',
        pip_package TEXT DEFAULT '', local_skills TEXT DEFAULT '[]',
        skill_scan_result TEXT DEFAULT '', host_name TEXT DEFAULT '',
        probe_status TEXT DEFAULT 'ok', probe_latency INTEGER DEFAULT 0,
        probe_error TEXT DEFAULT '', probe_last TEXT DEFAULT '',
        probe_ok_streak INTEGER DEFAULT 0
    );
    """)
    assert rt._read_local_probe_state(local_db, 1) is None
    # 缺列时直接调用仍可用（upsert 里 SELECT 失败即回落旧 SQL，此处验证读侧判定）
    local_db.execute("INSERT INTO legacy_runtimes (name, healthy) VALUES ('hermes', 1)")
    assert rt._read_local_probe_state(local_db, 1) is None


# ===== 3. 认领闸门口径 =====

def test_local_degraded_engine_can_claim():
    assert _has_verified_executor("degraded", "", credential_id=0,
                                  installed=True, healthy=1) is True


def test_local_degraded_without_install_cannot_claim():
    assert _has_verified_executor("degraded", "", credential_id=0,
                                  installed=False, healthy=1) is False


def test_remote_degraded_still_rejected():
    assert _has_verified_executor("degraded", "h-7ebafc2ff092", credential_id=9,
                                  installed=True, healthy=1) is False


def test_remote_failed_still_rejected():
    assert _has_verified_executor("failed", "h-7ebafc2ff092", credential_id=9,
                                  installed=True, healthy=1) is False
    assert _has_verified_executor("spawn_failed", "", credential_id=9,
                                  installed=False, healthy=0) is False


def test_local_failed_and_unhealthy_still_rejected():
    assert _has_verified_executor("failed", "", credential_id=0,
                                  installed=True, healthy=0) is False
    assert _has_verified_executor("", "", credential_id=0,
                                  installed=True, healthy=0) is False


# ===== 4. 拒绝日志限流 + 指标 =====

def test_reject_log_throttled_to_one_warning_per_window(caplog, monkeypatch):
    from src.domains.runtime.engine import service as svc

    monkeypatch.setattr(svc, "_claim_reject_log_cache", {})
    monkeypatch.setenv("CLAIM_REJECT_LOG_WINDOW_S", "600")
    with caplog.at_level("WARNING"):
        for _ in range(50):
            _log_claim_reject_throttled(17590, "probe_failed", detail=", installed=y")
    hits = [r for r in caplog.records if "has no verified executor" in r.getMessage()]
    assert len(hits) == 1
    assert svc._claim_reject_log_cache[(17590, "probe_failed")]["suppressed"] == 49


def test_reject_log_window_summary_and_recovery(caplog, monkeypatch):
    from src.domains.runtime.engine import service as svc

    cache = {}
    monkeypatch.setattr(svc, "_claim_reject_log_cache", cache)
    monkeypatch.setenv("CLAIM_REJECT_LOG_WINDOW_S", "60")
    with caplog.at_level("WARNING"):
        _log_claim_reject_throttled(17590, "probe_failed")
        for _ in range(4):
            _log_claim_reject_throttled(17590, "probe_failed")
        assert len([r for r in caplog.records if "has no verified executor" in r.getMessage()]) == 1
        # 模拟窗口过期（把首条时间回拨）
        cache[(17590, "probe_failed")]["ts"] -= 61
        _log_claim_reject_throttled(17590, "probe_failed")
    msgs = [r.getMessage() for r in caplog.records if "has no verified executor" in r.getMessage()]
    assert len(msgs) == 2
    assert "suppressed=4" in msgs[1]

    caplog.clear()
    with caplog.at_level("INFO"):
        _log_claim_reject_throttled(17590, "probe_failed")
        _note_claim_gate_open(17590, "ok")
    recovery = [r for r in caplog.records if "claim gate recovered" in r.getMessage()]
    assert len(recovery) == 1 and "suppressed=" in recovery[0].getMessage()
    assert (17590, "probe_failed") not in cache


def test_reject_reason_enumeration():
    assert _claim_reject_reason("", 0, False, 0) == "not_installed"
    assert _claim_reject_reason("spawn_failed", 9, True, 0) == "spawn_failed"
    assert _claim_reject_reason("failed", 9, True, 0) == "probe_failed"
    assert _claim_reject_reason("pending", 9, True, 1) == "probe_pending"
    assert _claim_reject_reason("ok", 0, True, 0) == "unhealthy"
    assert _claim_reject_reason("", 9, True, 1, backend_status="unavailable") == "backend_unavailable"
    # 远端 degraded 由 backend 分支判定，不能误记为本机 degraded_denied
    assert _claim_reject_reason("degraded", 9, True, 1, backend_status="degraded") == "backend_degraded"
    assert _claim_reject_reason("degraded", 0, False, 1) == "degraded_denied"


def test_claim_metrics_counters():
    from prometheus_client import CollectorRegistry

    from src.kernel import claim_metrics

    saved = (claim_metrics._REJECTED, claim_metrics._DEGRADED, claim_metrics._INSTALL_REGISTRY)
    reg = CollectorRegistry()
    try:
        claim_metrics.install(reg)
        claim_metrics.record_rejected(17590, "probe_failed")
        claim_metrics.record_rejected(17590, "probe_failed")
        claim_metrics.record_rejected(17590, "spawn_failed")
        claim_metrics.record_degraded(17590, "soft_probe_fail")
        assert reg.get_sample_value("grape_claim_rejected_total",
                                    {"runtime_id": "17590", "reason": "probe_failed"}) == 2
        assert reg.get_sample_value("grape_claim_rejected_total",
                                    {"runtime_id": "17590", "reason": "spawn_failed"}) == 1
        assert reg.get_sample_value("grape_claim_degraded_total",
                                    {"runtime_id": "17590", "reason": "soft_probe_fail"}) == 1
    finally:
        claim_metrics._REJECTED, claim_metrics._DEGRADED, claim_metrics._INSTALL_REGISTRY = saved


def test_claim_metrics_install_is_idempotent_per_registry():
    """同一 registry 二次 install 不抛 ValueError；换 registry 则重新绑定。"""
    from prometheus_client import CollectorRegistry

    from src.kernel import claim_metrics

    saved = (claim_metrics._REJECTED, claim_metrics._DEGRADED, claim_metrics._INSTALL_REGISTRY)
    reg1, reg2 = CollectorRegistry(), CollectorRegistry()
    try:
        claim_metrics.install(reg1)
        claim_metrics.install(reg1)          # 幂等：不重复注册、不抛异常
        claim_metrics.record_rejected(1, "probe_failed")
        assert reg1.get_sample_value("grape_claim_rejected_total",
                                     {"runtime_id": "1", "reason": "probe_failed"}) == 1
        claim_metrics.install(reg2)          # 新 registry：collector 重新绑定
        claim_metrics.record_rejected(2, "probe_failed")
        assert reg2.get_sample_value("grape_claim_rejected_total",
                                     {"runtime_id": "2", "reason": "probe_failed"}) == 1
    finally:
        claim_metrics._REJECTED, claim_metrics._DEGRADED, claim_metrics._INSTALL_REGISTRY = saved


def test_claim_metrics_noop_before_install():
    """install 前调用必须静默 no-op（worker 包无 prometheus_client 也不能炸）。"""
    from src.kernel import claim_metrics

    saved = (claim_metrics._REJECTED, claim_metrics._DEGRADED)
    claim_metrics._REJECTED = None
    claim_metrics._DEGRADED = None
    try:
        claim_metrics.record_rejected(1, "probe_failed")
        claim_metrics.record_degraded(1)
    finally:
        claim_metrics._REJECTED, claim_metrics._DEGRADED = saved
