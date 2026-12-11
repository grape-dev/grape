"""Issue #4848：沙箱引擎健康分剔除平台侧拒绝 + 自愈复位 + 卡片双维度。

背景（88-sandbox 17953/17954）：平台侧 throttle 判 failed 被计入引擎健康分，
score 14/7 跌破阈值 30 后被 claim_by_tag 长期拒派；而 score<阈值 → 拒派 →
永远拿不到任务成功回补 → 自锁。本用例覆盖本单新增的两块：

1. 健康统计口径（承接 #4888 的 failure_category='sandbox_resource' 结构化标记）：
   - 平台侧拒绝行不计入 total/failed/failed_effective/连败；
   - 但单列 failed_platform / failed_platform_effective 计数可观测（不静默丢弃）；
   - last_self_failure_at 只反映引擎自因失败（平台拒绝不刷新它）。
2. 沙箱引擎自动复位（复用 health_reset_at 赦免语义）：
   - 触发：沙箱类引擎 + 心跳在线 + 当前会被拒派 + 近 N 分钟无自因失败 + 距上次复位超 N；
   - 不触发：非沙箱引擎 / 失联 / 分数仍健康 / 近期有自因失败 / 刚复位过；
   - 复位后当轮按新窗口重算，分数回升、拒派解除。
3. 卡片双维度：engine-status 条目同时透出 health_score 与 dispatch_blocked。
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import health_scorer

RIDS = (48481, 48482, 48483)


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id LIKE ?", ("t_4848_%",))
        c.execute("DELETE FROM grape_t_engine_lifecycle_audit WHERE runtime_id IN (?,?,?)",
                  RIDS)
        for rid in RIDS:
            c.execute("DELETE FROM runtime_health_scores WHERE runtime_id=?", (rid,))
            c.execute("DELETE FROM agent_runtimes WHERE id=?", (rid,))
        db.commit()


@pytest.fixture(autouse=True)
def _fixture():
    _clean()
    health_scorer.invalidate_cache()
    yield
    _clean()
    health_scorer.invalidate_cache()


def _insert_runtime(rid, *, runtime_type="cloud", status="online", healthy=1,
                    installed=1, last_seen=None, probe_ok_streak=0, probe_last="",
                    probe_status="", health_reset_at="", runtime_info='{"provider_id": 3}'):
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, "
            "installed, last_seen_at, probe_ok_streak, probe_last, probe_status, "
            "health_reset_at, runtime_type, runtime_info) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, "issue4848-%s" % rid, 1, status, healthy, installed,
             last_seen or datetime.now(timezone.utc).isoformat(),
             probe_ok_streak, probe_last, probe_status, health_reset_at,
             runtime_type, runtime_info))
        db.commit()


def _insert_task(tid, status, *, minutes_ago=40, runtime_id=None, category="",
                 exit_code=None):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, attempts, status, "
            "created_at, completed_at, prompt, exit_code, failure_category) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tid, tid, runtime_id, 0, status, ts, ts, "", exit_code, category))
        db.commit()


def _reset_at(rid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT health_reset_at FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
    return (row[0] or "") if row else ""


# ── 统计口径 ────────────────────────────────────────────────

def test_aggregate_counts_platform_rows_separately():
    """平台侧拒绝：不计入失败预算，但单列 failed_platform 可观测。"""
    now = datetime.now(timezone.utc)
    rows = [
        ("failed", (now - timedelta(hours=1)).isoformat(), -1, "sandbox_resource"),
        ("failed", (now - timedelta(hours=1)).isoformat(), -1, "sandbox_resource"),
        ("failed", (now - timedelta(hours=4)).isoformat(), -1, ""),
        ("completed", (now - timedelta(hours=2)).isoformat(), 0, ""),
    ]
    agg = health_scorer._aggregate_task_rows(
        rows, "2020-01-01T00:00:00", last_status="completed")
    assert agg["failed_platform"] == 2
    assert agg["failed_platform_effective"] == 2
    assert agg["total"] == 2          # 平台拒绝行不占失败预算
    assert agg["failed"] == 1
    assert agg["completed"] == 1
    assert agg["last_self_failure_at"].startswith(
        (now - timedelta(hours=4)).isoformat()[:19])


def test_aggregate_legacy_rows_without_category_unchanged():
    """旧库 3 列行（无 failure_category）保持原口径：全部计入失败。"""
    now = datetime.now(timezone.utc).isoformat()
    agg = health_scorer._aggregate_task_rows([("failed", now, -1)], "2020-01-01T00:00:00")
    assert agg["failed"] == 1 and agg["failed_platform"] == 0


def test_fetch_stats_exposes_platform_split():
    _insert_runtime(48481)
    for i in range(4):
        _insert_task("t_4848_plat_%d" % i, "failed", minutes_ago=60,
                     runtime_id=48481, category="sandbox_resource", exit_code=-1)
    _insert_task("t_4848_self_1", "failed", minutes_ago=90,
                 runtime_id=48481, exit_code=-1)
    stats = health_scorer._fetch_task_stats(48481)
    assert stats["failed_platform"] == 4
    assert stats["failed"] == 1
    assert stats["consecutive_failures"] == 1


# ── 自动复位 ────────────────────────────────────────────────

def _seed_blocked_engine(rid, **runtime_kwargs):
    """5 次 40 分钟前的自因失败 → 分数 0（<30 阈值），静默窗口已过且 probe 证据新鲜。"""
    _insert_runtime(rid, **runtime_kwargs)
    for i in range(5):
        _insert_task("t_4848_self_%s_%d" % (rid, i), "failed", minutes_ago=40,
                     runtime_id=rid, exit_code=-1)


def test_sandbox_auto_reset_recovers_score():
    _seed_blocked_engine(48481)
    data = health_scorer._compute_and_persist(48481)
    reset_at = _reset_at(48481)
    assert reset_at, "沙箱引擎满足自愈条件时应急免点复位"
    assert data["health_auto_reset_at"] == reset_at
    assert data["health_score"] == 100, "复位后按新窗口重算，分数当轮回升"
    assert data["health_abnormal"] is False
    # 复位 = 统计窗口前移到复位点（与人工 reset_health 同一赦免语义）：窗口内的
    # 失败信息口径同样被赦免，审计真源仍是 agent_tasks / events。
    assert data["total_tasks"] == 0
    assert data["failed_tasks"] == 0


def test_local_engine_not_auto_reset():
    _seed_blocked_engine(48482, runtime_type="local", runtime_info="{}")
    data = health_scorer._compute_and_persist(48482)
    assert _reset_at(48482) == ""
    assert data["health_score"] < 30


def test_offline_sandbox_not_auto_reset():
    _seed_blocked_engine(48483, status="offline", healthy=0,
                         last_seen=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    data = health_scorer._compute_and_persist(48483)
    assert _reset_at(48483) == ""
    assert data["health_score"] == 0


def test_recent_self_failure_blocks_auto_reset():
    """近 N 分钟仍有自因失败 → 不复位（防掩盖真实故障）。"""
    _insert_runtime(48481)
    for i in range(5):
        _insert_task("t_4848_recent_%d" % i, "failed", minutes_ago=5,
                     runtime_id=48481, exit_code=-1)
    data = health_scorer._compute_and_persist(48481)
    assert _reset_at(48481) == ""
    assert data["health_score"] < 30


def test_recent_platform_rejection_does_not_block_auto_reset():
    """平台侧拒绝不是自因失败，不应挡住自愈（本单核心）：旧自因失败 + 近 5 分钟 throttle。"""
    _insert_runtime(48481)
    for i in range(5):
        _insert_task("t_4848_oldself_%d" % i, "failed", minutes_ago=50,
                     runtime_id=48481, exit_code=-1)
    _insert_task("t_4848_recentplat", "failed", minutes_ago=5, runtime_id=48481,
                 category="sandbox_resource", exit_code=-1)
    stats_before = health_scorer._fetch_task_stats(48481)
    assert stats_before["failed_platform"] == 1
    assert stats_before["consecutive_failures"] == 5, (
        "平台侧拒绝行不打断也不增加连败链；近 5 分钟的 throttle 不算自因失败")
    data = health_scorer._compute_and_persist(48481)
    assert _reset_at(48481), "近期的平台侧拒绝不计入自因失败，不应阻断自愈"
    assert data["health_score"] == 100


def test_healthy_sandbox_not_auto_reset():
    _insert_runtime(48481)
    for i in range(5):
        _insert_task("t_4848_ok_%d" % i, "completed", minutes_ago=20, runtime_id=48481)
    data = health_scorer._compute_and_persist(48481)
    assert _reset_at(48481) == ""
    assert data["health_score"] == 100


def test_recent_reset_not_repeated():
    """刚复位过（<静默窗口）→ 直调闸函数也必须拒绝，避免每轮刷新刷写。

    经 _compute_and_persist 走不到该分支：复位点会前移统计窗口，旧失败落在窗口外
    → total=0 → 健康 → 早退；所以这里直调闸函数验证「距上次复位」守卫本身。
    """
    recent_reset = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    _insert_runtime(48481, health_reset_at=recent_reset)
    stats = {"last_self_failure_at": ""}
    assert health_scorer._maybe_auto_reset_sandbox(
        48481, stats, True, 0, True, 0, "low_score") == ""
    assert _reset_at(48481) == recent_reset


def test_zero_quiet_window_falls_back_to_default(monkeypatch):
    """env=0 不允许把静默窗口坍塌成「每轮洗白」——按默认 30 分钟处理（QA R3）。"""
    monkeypatch.setenv("HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES", "0")
    _insert_runtime(48481)
    for i in range(5):
        _insert_task("t_4848_quiet_%d" % i, "failed", minutes_ago=5,
                     runtime_id=48481, exit_code=-1)
    data = health_scorer._compute_and_persist(48481)
    assert _reset_at(48481) == ""
    assert data["health_score"] < 30


def test_invalid_quiet_window_env_falls_back_on_import_and_run(monkeypatch):
    """坏 env 在导入期与运行期都回落 30 分钟，不炸模块（QA Optional/Required R6）。"""
    monkeypatch.setenv("HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES", "not-a-number")
    assert health_scorer._sandbox_auto_reset_quiet_seconds() == 30.0 * 60.0
    _insert_runtime(48481)
    for i in range(5):
        _insert_task("t_4848_badenv_%d" % i, "failed", minutes_ago=5,
                     runtime_id=48481, exit_code=-1)
    assert health_scorer._compute_and_persist(48481)["health_score"] < 30
    assert _reset_at(48481) == ""


def test_auto_reset_does_not_require_probe_evidence():
    """probe 证据新鲜会把连败按 0、分数下限抬到 50，is_healthy 必真；若再要求
    probe 证据作自愈门槛，本通道将永远不可达（死代码）。因此只做同源判定。"""
    _seed_blocked_engine(48481, probe_ok_streak=0)
    data = health_scorer._compute_and_persist(48481)
    assert _reset_at(48481)
    assert data["health_score"] == 100


def test_probe_evidence_healthy_engine_not_auto_reset():
    """probe 证据把连败按 0 后引擎已健康 → 不得写赦免点清历史（QA 设备 F1）。"""
    _insert_runtime(48481, probe_ok_streak=1,
                    probe_last=datetime.now(timezone.utc).isoformat())
    for i in range(5):
        _insert_task("t_4848_probe_%d" % i, "failed", minutes_ago=40,
                     runtime_id=48481, exit_code=-1)
    data = health_scorer._compute_and_persist(48481)
    assert data["health_score"] >= 30
    assert data["health_abnormal"] is False
    assert _reset_at(48481) == "", "已被 probe 证据判定健康，不应再写赦免点"


def test_auto_reset_writes_lifecycle_audit():
    """自动复位落引擎生命周期审计（QA 架构 C3）。"""
    import json
    _seed_blocked_engine(48481)
    data = health_scorer._compute_and_persist(48481)
    assert data["health_auto_reset_at"]
    with db_lock:
        row = db.cursor().execute(
            "SELECT kind, runtime_name, detail FROM grape_t_engine_lifecycle_audit "
            "WHERE runtime_id=? AND kind='health_auto_reset' "
            "ORDER BY id DESC LIMIT 1", (48481,)).fetchone()
    assert row, "自动复位必须写生命周期审计"
    detail = json.loads(row[2])
    assert detail["reason"] in ("low_score", "consecutive_failures")
    assert detail["threshold"] == health_scorer._HEALTH_THRESHOLD


def test_auto_reset_increments_counter():
    """自动复位自增 Prometheus 计数器（QA 架构 A13）。"""
    c = health_scorer._sandbox_auto_reset_total
    if c is None:
        pytest.skip("prometheus_client 不可用（降级形态）")
    before = c.labels(reason="consecutive_failures")._value.get()
    _seed_blocked_engine(48481)
    health_scorer._compute_and_persist(48481)
    after = c.labels(reason="consecutive_failures")._value.get()
    assert after == before + 1


def test_runtime_info_marks_sandbox_type():
    _insert_runtime(48482, runtime_type="anything", runtime_info='{"provider_id": 7}')
    assert health_scorer._is_sandbox_runtime(48482) is True
    _insert_runtime(48483, runtime_type="local", runtime_info="{}")
    assert health_scorer._is_sandbox_runtime(48483) is False


# ── 卡片双维度 ──────────────────────────────────────────────

def test_engine_status_entry_exposes_dispatch_blocked():
    from src.domains.mgmt.routes import scenes as mgmt_scenes
    now = datetime.now(timezone.utc).isoformat()
    with mock.patch.object(mgmt_scenes._rt_scenes, "runtime_health_row",
                           return_value=("引擎#48481", "issue4848", 0, "online", 1, 1, now)), \
         mock.patch("src.domains.runtime.public.get_health_score",
                    return_value={"health_score": 12, "health_abnormal": True,
                                  "health_reason": "low_score"}), \
         mock.patch("src.domains.runtime.engine.dispatch_decision.evaluate_engine_dispatch",
                    return_value={"eligible": False, "reason_code": "engine_unhealthy"}):
        entry = mgmt_scenes._engine_health_entry(48481, "coding")
    assert entry["health_score"] == 12
    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "engine_unhealthy"


def test_engine_status_entry_not_blocked_when_eligible():
    from src.domains.mgmt.routes import scenes as mgmt_scenes
    now = datetime.now(timezone.utc).isoformat()
    with mock.patch.object(mgmt_scenes._rt_scenes, "runtime_health_row",
                           return_value=("引擎#48481", "issue4848", 0, "online", 1, 1, now)), \
         mock.patch("src.domains.runtime.public.get_health_score",
                    return_value={"health_score": 92, "health_abnormal": False,
                                  "health_reason": ""}), \
         mock.patch("src.domains.runtime.engine.dispatch_decision.evaluate_engine_dispatch",
                    return_value={"eligible": True, "reason_code": ""}):
        entry = mgmt_scenes._engine_health_entry(48481, "coding")
    assert entry["dispatch_blocked"] is False
    assert entry["dispatch_block_reason"] == ""


def test_engine_status_dispatch_fallback_uses_health_flag():
    """派发判定抛错 → 回退健康异常口径，不伪造可派发（QA R6/F5）。"""
    from src.domains.mgmt.routes import scenes as mgmt_scenes
    now = datetime.now(timezone.utc).isoformat()
    with mock.patch.object(mgmt_scenes._rt_scenes, "runtime_health_row",
                           return_value=("引擎#48481", "issue4848", 0, "online", 1, 1, now)), \
         mock.patch("src.domains.runtime.public.get_health_score",
                    return_value={"health_score": 12, "health_abnormal": True,
                                  "health_reason": "low_score"}), \
         mock.patch("src.domains.runtime.engine.dispatch_decision.evaluate_engine_dispatch",
                    side_effect=RuntimeError("decision unavailable")):
        entry = mgmt_scenes._engine_health_entry(48481, "coding")
    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "low_score"


def test_engine_status_missing_health_not_reported_dispatchable():
    """健康档缺失 + 判定降级 → dispatch_blocked 必须为 True（QA 设备 F3）。"""
    from src.domains.mgmt.routes import scenes as mgmt_scenes
    now = datetime.now(timezone.utc).isoformat()
    with mock.patch.object(mgmt_scenes._rt_scenes, "runtime_health_row",
                           return_value=("引擎#48481", "issue4848", 0, "online", 1, 1, now)), \
         mock.patch("src.domains.runtime.public.get_health_score", return_value=None), \
         mock.patch("src.domains.runtime.engine.dispatch_decision.evaluate_engine_dispatch",
                    side_effect=RuntimeError("decision unavailable")):
        entry = mgmt_scenes._engine_health_entry(48481, "coding")
    assert entry["health_score"] is None
    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "health_unavailable"


def test_engine_status_dispatch_degraded_healthy_not_dispatchable():
    """判定降级但健康侧正常 → 仍不得报可派发（QA F5 缺口格）。"""
    from src.domains.mgmt.routes import scenes as mgmt_scenes
    now = datetime.now(timezone.utc).isoformat()
    with mock.patch.object(mgmt_scenes._rt_scenes, "runtime_health_row",
                           return_value=("引擎#48481", "issue4848", 0, "online", 1, 1, now)), \
         mock.patch("src.domains.runtime.public.get_health_score",
                    return_value={"health_score": 92, "health_abnormal": False,
                                  "health_reason": ""}), \
         mock.patch("src.domains.runtime.engine.dispatch_decision.evaluate_engine_dispatch",
                    side_effect=RuntimeError("decision unavailable")):
        entry = mgmt_scenes._engine_health_entry(48481, "coding")
    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "health_unavailable"


def test_dashboard_view_renders_dispatch_blocked_marker():
    """卡片双维度前端标记不得静默丢失（QA R6）。"""
    import pathlib
    vue = (pathlib.Path(__file__).resolve().parents[2]
           / "src/api/frontend/app/src/views/DashboardView.vue")
    text = vue.read_text(encoding="utf-8")
    # #6501 superseded the single-key badge with the dispatchBlockLabel() family
    # (engine_blocked_* locale keys) fed by classifyEngineHealth's blocked state;
    # the retired engineDispatchBlocked helper and its comment were removed as
    # dead code — assert the live consumption instead.
    assert "dispatchBlockLabel" in text
    assert "engine_blocked_anomaly" in text
    assert "dispatch_blocked: !!(mh && mh.dispatch_blocked)" in text