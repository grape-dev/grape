"""Issue #5007：看板 Events/Week 周 cutoff 时间口径回归测试。

背景：dashboard 由 ``src/api/routes/`` 迁入 ``src/domains/insight/routes/`` 时，
PR #1018（9b6ccf5897）的存储层时钟修复未随迁——``_week_cutoff`` 回退为
``_time.strftime(..., _time.gmtime(_time.time() - 7 * 86400))``（UTC 字面量）。

``events.created_at`` 表默认值：MySQL=NOW()（+08 墙钟）、SQLite=UTC。cutoff
用 gmtime（UTC）在 MySQL 部署下实际统计窗口 = 7d+8h（多计入 8h 前的事件）。
同族修复 ``src/domains/runtime/event_store.py``（去重 60s 窗）完好，本次不动。

修复：``_week_cutoff = db_now_str(-7 * 86400)``（与 created_at 写入时钟同源，
MySQL=CST 墙钟 / SQLite=UTC），导入并入顶部
``from src.api.time_utils import normalize_event_time, db_now_str``。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

FMT = "%Y-%m-%d %H:%M:%S"
_DASH = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains",
                     "insight", "routes", "dashboard.py")


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def _capture_week_cutoff(monkeypatch, backend: str):
    """调 get_dashboard，捕获实际传给 event_dashboard_metrics 的 week_cutoff。"""
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public
    from src.api import time_utils
    from src.api import deps

    monkeypatch.setattr(time_utils, "_db_backend", lambda: backend)
    # 测试库无托管记录：跳过托管校验（本测试只关心 cutoff 时间口径）
    monkeypatch.setattr(deps, "check_repo_access", lambda *_a, **_k: None)

    captured = {}

    def _fake_metrics(_keys, week_cutoff: str = ""):
        captured["cutoff"] = week_cutoff
        return {"total_issues": 0, "completed": 0, "failed": 0,
                "events_week": 0, "avg_duration": None}

    monkeypatch.setattr(rt_public, "event_dashboard_metrics", _fake_metrics,
                        raising=False)
    resp = dashboard.get_dashboard(owner="org", repo="tz-window", user=_user())
    assert isinstance(resp, dict), resp
    return captured.get("cutoff"), resp


def test_week_cutoff_follows_mysql_storage_clock(monkeypatch):
    """MySQL 口径：cutoff 必须是 +08 墙钟的 7 天前（与 NOW() 写入同源）。

    旧实现（gmtime UTC）在此口径下比存储层时钟早 8 小时——统计窗口放大到
    7d+8h；修复后窗口精确 7 天。
    """
    cutoff, _ = _capture_week_cutoff(monkeypatch, "mysql")
    assert cutoff, "get_dashboard 未调用 event_dashboard_metrics（cutoff 未捕获）"
    got = datetime.strptime(cutoff, FMT)
    expected = datetime.now(timezone.utc).replace(tzinfo=None) \
        + timedelta(hours=8) - timedelta(days=7)
    assert abs((got - expected).total_seconds()) < 10, (
        f"MySQL 口径 cutoff 应为 7 天前的 +08 墙钟，got={cutoff}")


def test_week_cutoff_sqlite_window_stays_exact(monkeypatch):
    """SQLite 口径：cutoff 与 datetime('now') 同为 UTC，窗口精确 7 天。"""
    cutoff, _ = _capture_week_cutoff(monkeypatch, "sqlite")
    assert cutoff, "get_dashboard 未调用 event_dashboard_metrics（cutoff 未捕获）"
    got = datetime.strptime(cutoff, FMT)
    expected = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
    assert abs((got - expected).total_seconds()) < 10, (
        f"SQLite 口径 cutoff 应为 7 天前的 UTC，got={cutoff}")


def test_dashboard_route_has_no_gmtime_cutoff():
    """源码护栏：dashboard 路由内不得再出现 gmtime 周截止形态（防迁移再回潮）。"""
    with open(_DASH, encoding="utf-8") as f:
        src = f.read()
    # 旧回归形态：gmtime 生成周 cutoff
    assert "gmtime(_time.time() - 7 * 86400)" not in src, \
        "dashboard 路由内 gmtime 周 cutoff 回潮（Issue #5007）"
    assert "_week_cutoff = db_now_str(-7 * 86400)" in src, \
        "dashboard 路由必须用 db_now_str 生成周 cutoff（Issue #5007）"


def test_event_store_sibling_fix_untouched():
    """同族修复 event_store.py 的 db_now_str 去重窗保持完好（本次不改动）。"""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains",
                        "runtime", "event_store.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    assert "cutoff = db_now_str(-window_seconds)" in src
