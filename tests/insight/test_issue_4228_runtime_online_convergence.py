"""Issue #4228：驾驶舱 runtimes 汇总计数与明细 status 同判据收敛。

缺陷：ops/overview 对 credential_id=0 的本机引擎无条件计在线
（`is_online = (cid or 0) == 0 or base_health == "online"`），而 list 元素的
status 取自 `agent_runtimes.status` 原始列——同一响应里可以 `online=1` 而
`list[0].status="offline"` / `healthy=false`。

修复（Spec 方案 A）：
- 每条引擎先派生一个「可用」布尔值：`installed && healthy`（本机，走
  ``engine_health_ok`` 唯一真源）或「status 在线 + healthy + 心跳新鲜」（远端），
  再叠加探活闸门（#3928 四态 degraded/unavailable → 不计在线）；
- list[].status 与 online/offline 计数**都**由该布尔值产出，计数再由 list 累计，
  因此 online + offline == total == len(list) 且逐条一致。

三场景对应 Spec 验收：本机未安装 / 本机健康 / 远端心跳超时（回归）。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

LOCAL_RID = 9101
LOCAL_OK_RID = 9102
REMOTE_STALE_RID = 9103
REMOTE_FRESH_RID = 9104
REMOTE_PROBE_FAIL_RID = 9105


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _row(rid, name, cid, status, last_seen, healthy, installed, probe_status="pending",
         probe_error="", cred_status=None, cred_pk=None, host="host-a",
         probe_reason=""):
    """按 dashboard_runtime_rows 的列序构造一行（installed 之后是 probe_reason）。"""
    return (
        rid, name, cid, status, last_seen, name, healthy, 0, 2, "1.0.0",
        None, None, cred_status, cred_pk, host,
        probe_status, 0, "", probe_error, 0, installed, probe_reason,
    )


def _overview(monkeypatch, rows, probe_results):
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "dashboard_runtime_rows",
                        lambda *a, **k: list(rows), raising=True)
    # 本机引擎探活结果走内存（engine_probe），远端走 DB 列
    monkeypatch.setattr(dashboard, "get_probe_results",
                        lambda: dict(probe_results), raising=True)
    # 健康分对不存在的 runtime id 会现算落表，测试只关心在线口径，直接短路
    monkeypatch.setattr(rt_public, "get_health_score",
                        lambda *a, **k: {}, raising=True)
    return dashboard.get_ops_overview(repo="", user=_user())


def _assert_counts_consistent(runtimes):
    """汇总计数必须与明细逐条一致（Spec 验收 2）。"""
    items = runtimes["list"]
    assert runtimes["total"] == len(items)
    assert runtimes["online"] == sum(1 for r in items if r["status"] == "online")
    assert runtimes["offline"] == sum(1 for r in items if r["status"] == "offline")
    assert runtimes["online"] + runtimes["offline"] == runtimes["total"]
    assert sum(runtimes["by_mode"].values()) == runtimes["online"]


def test_local_engine_not_installed_counts_offline(monkeypatch):
    """本机引擎 installed=0 / probe_error="not installed" → online=0/offline=1（验收 1）。"""
    rows = [_row(LOCAL_RID, "hermes", 0, "offline", _iso(0.2), healthy=0, installed=0,
                 probe_status="skip", probe_error="not installed")]
    probe = {"hermes": {"status": "skip", "latency": 0, "last_probe": _iso(0.2),
                        "error": "not installed"}}

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    assert runtimes["total"] == 1
    assert runtimes["online"] == 0
    assert runtimes["offline"] == 1
    only = runtimes["list"][0]
    assert only["status"] == "offline"
    assert only["health"] == "offline"
    assert only["probe_error"] == "not installed"
    _assert_counts_consistent(runtimes)


def test_local_engine_healthy_counts_online(monkeypatch):
    """本机引擎健康（installed=1/healthy=1/probe ok）→ online=1，明细同为 online（验收 2）。"""
    rows = [_row(LOCAL_OK_RID, "hermes", 0, "online", _iso(0.1), healthy=1, installed=1,
                 probe_status="ok")]
    probe = {"hermes": {"status": "ok", "latency": 0.4, "last_probe": _iso(0.1), "error": ""}}

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    assert runtimes["online"] == 1
    assert runtimes["offline"] == 0
    only = runtimes["list"][0]
    assert only["status"] == "online"
    assert only["health"] == "idle"
    _assert_counts_consistent(runtimes)


def test_remote_heartbeat_timeout_unchanged(monkeypatch):
    """远端心跳超时：online/offline 与改前一致（status=online 但心跳 10 分钟前，验收 3）。"""
    rows = [_row(REMOTE_STALE_RID, "hermes-remote", 7, "online", _iso(10),
                 healthy=1, installed=1, probe_status="ok",
                 cred_status="active", cred_pk=7)]
    # 改前口径：derive_runtime_health(status=online, 10min 前) == recently_lost → 不计在线
    from src.domains.runtime.public import derive_runtime_health
    assert derive_runtime_health("online", rows[0][4]) == "recently_lost"

    runtimes = _overview(monkeypatch, rows, {})["runtimes"]

    assert runtimes["online"] == 0
    assert runtimes["offline"] == 1
    only = runtimes["list"][0]
    assert only["status"] == "offline"
    assert only["health"] == "recently_lost"
    _assert_counts_consistent(runtimes)


def test_mixed_runtimes_stay_consistent(monkeypatch):
    """混合 N 条（本机未安装/本机健康/远端新鲜/远端超时/远端探活失败）逐条一致。"""
    rows = [
        _row(LOCAL_RID, "hermes", 0, "offline", _iso(0.2), healthy=0, installed=0,
             probe_status="failed", probe_error="not installed"),
        _row(LOCAL_OK_RID, "codex", 0, "online", _iso(0.1), healthy=1, installed=1,
             probe_status="ok"),
        _row(REMOTE_FRESH_RID, "hermes-remote", 8, "online", _iso(0.05), healthy=1,
             installed=1, probe_status="ok", cred_status="active", cred_pk=8),
        _row(REMOTE_STALE_RID, "codex-remote", 9, "online", _iso(10), healthy=1,
             installed=1, probe_status="ok", cred_status="active", cred_pk=9),
        _row(REMOTE_PROBE_FAIL_RID, "opencode-remote", 10, "online", _iso(0.05),
             healthy=1, installed=1, probe_status="failed",
             probe_error="spawn failed", cred_status="active", cred_pk=10),
    ]
    probe = {
        "hermes": {"status": "skip", "latency": 0, "last_probe": _iso(0.2),
                   "error": "not installed"},
        "codex": {"status": "ok", "latency": 0.3, "last_probe": _iso(0.1), "error": ""},
    }

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    by_id = {r["id"]: r for r in runtimes["list"]}
    assert by_id[LOCAL_RID]["status"] == "offline"
    assert by_id[LOCAL_OK_RID]["status"] == "online"
    assert by_id[REMOTE_FRESH_RID]["status"] == "online"
    assert by_id[REMOTE_STALE_RID]["status"] == "offline"
    # 远端探活失败（#3928 degraded/unavailable）即使心跳新鲜也不计在线——
    # 否则明细 probe_status/probe_error 与本条 status 又对不上
    assert by_id[REMOTE_PROBE_FAIL_RID]["status"] == "offline"
    assert runtimes["total"] == 5
    assert runtimes["online"] == 2
    assert runtimes["offline"] == 3
    _assert_counts_consistent(runtimes)


def test_local_unconditional_online_bubble_is_gone():
    """源级守卫：`(cid or 0) == 0 or base_health == "online"` 兜底不得回潮。"""
    here = os.path.dirname(os.path.abspath(__file__))
    src = open(os.path.join(here, "..", "..", "src", "domains", "insight",
                            "routes", "dashboard.py"), encoding="utf-8").read()
    assert '(cid or 0) == 0 or base_health == "online"' not in src
    # 汇总计数必须由 list 派生（同判据的机械证据）
    assert 'runtimes_online = sum(1 for _rt in runtime_list' in src
    assert "engine_health_ok" in src


def test_probe_gate_maps_probe_status_to_backend_state():
    """探活闸门复用 #3928 四态：未安装/spawn 失败判死，pending 不判死。"""
    from src.domains.runtime.public import probe_blocks_backend

    assert probe_blocks_backend("hermes", "skip", "not installed") is True
    assert probe_blocks_backend("hermes", "failed", "") is True
    assert probe_blocks_backend("hermes", "spawn_failed", "spawn error") is True
    assert probe_blocks_backend("hermes", "pending", "") is False
    assert probe_blocks_backend("hermes", "ok", "") is False
    # 未纳管引擎名 → unknown，不误伤（保持旧行为）
    assert probe_blocks_backend("not-a-real-engine", "failed", "") is False