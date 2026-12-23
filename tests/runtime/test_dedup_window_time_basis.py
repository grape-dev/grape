"""去重近窗（60s）时间口径回归测试。

events.created_at 在 MySQL 下由 NOW() 写成 CST 墙钟、在 SQLite 下由
datetime('now') 写成 UTC；近窗 cutoff 必须与写入侧同源（db_now_str），
否则 MySQL 部署下窗口会偏移 8 小时，同键事件被大面积误判为重复。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock
from src.kernel import time_utils
from src.domains.runtime.event_store import find_recent_same_event

init_database()

REPO = "gitcode:org/tz-window"
ISSUE = "#7777"
AGENT = "qa"
ETYPE = "issue_updated"
FMT = "%Y-%m-%d %H:%M:%S"


def _clear():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO,))
        db.commit()


def _insert_at(created_at: str, event_type: str = ETYPE) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, created_at) "
            "VALUES (?,?,?,?,?)",
            (REPO, ISSUE, event_type, AGENT, created_at))
        seq = c.lastrowid or 0
        db.commit()
        return seq


def test_db_now_str_follows_storage_clock_sqlite(monkeypatch):
    """SQLite 口径：db_now_str 与 datetime('now') 同为 UTC 墙钟。"""
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "sqlite")
    got = datetime.strptime(time_utils.db_now_str(), FMT)
    expected = datetime.now(timezone.utc).replace(tzinfo=None)
    assert abs((got - expected).total_seconds()) < 10


def test_db_now_str_follows_storage_clock_mysql(monkeypatch):
    """MySQL 口径：db_now_str 返回 +08 本地墙钟（与 NOW() 写入的 created_at 同源）。"""
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
    got = datetime.strptime(time_utils.db_now_str(), FMT)
    expected = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)
    assert abs((got - expected).total_seconds()) < 10


def test_db_now_str_offset_is_exact(monkeypatch):
    """-60s 偏移必须精确落在 60 秒前（不因时区换算漂移）。"""
    for backend in ("sqlite", "mysql"):
        monkeypatch.setattr(time_utils, "_db_backend", lambda b=backend: b)
        now = datetime.strptime(time_utils.db_now_str(), FMT)
        past = datetime.strptime(time_utils.db_now_str(-60), FMT)
        assert abs((now - past).total_seconds() - 60) < 2


def test_recent_window_does_not_over_dedup_with_mysql_clock(monkeypatch):
    """MySQL 墙钟下，26 分钟前的事件不构成 60s 内重复；10 秒前仍判重。"""
    _clear()
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "mysql")
    local_now = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)

    _insert_at((local_now - timedelta(minutes=26)).strftime(FMT))
    assert find_recent_same_event(REPO, ISSUE, AGENT, 60) == 0, \
        "26 分钟前的事件被误判为 60s 内重复（时区口径回归）"

    seq = _insert_at((local_now - timedelta(seconds=10)).strftime(FMT))
    assert find_recent_same_event(REPO, ISSUE, AGENT, 60) == seq, \
        "10 秒前的重复投递应当判重"
    _clear()


def test_recent_window_sqlite_behavior_unchanged(monkeypatch):
    """SQLite 口径：60s 内判重、61 分钟前放行。"""
    _clear()
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "sqlite")
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    _insert_at((utc_now - timedelta(minutes=61)).strftime(FMT))
    assert find_recent_same_event(REPO, ISSUE, AGENT, 60) == 0
    seq = _insert_at((utc_now - timedelta(seconds=5)).strftime(FMT))
    assert find_recent_same_event(REPO, ISSUE, AGENT, 60) == seq
    _clear()


def test_recent_query_ignores_exempt_event_types(monkeypatch):
    """豁免类型行不作为通用近窗命中源（a2a_event / 评论族）。"""
    _clear()
    monkeypatch.setattr(time_utils, "_db_backend", lambda: "sqlite")
    now = datetime.now(timezone.utc).replace(tzinfo=None).strftime(FMT)
    _insert_at(now, event_type="a2a_event")
    _insert_at(now, event_type="issue_comment")
    _insert_at(now, event_type="note_hook_pr")
    assert find_recent_same_event(REPO, ISSUE, AGENT, 60) == 0
    _clear()


def test_event_pipeline_dedup_uses_db_clock_helper():
    """源码护栏：去重② cutoff 必须由 db_now_str 生成，且不再按 event_type 判等。"""
    path = os.path.join(
        ROOT, "src", "domains", "runtime", "pipeline", "event_pipeline.py")
    with open(path, encoding="utf-8") as f:
        src = f.read()
    assert "db_now_str(" in src
    assert "_dt_local.now() + _td_local(seconds=-60)" not in src
    assert "AND event_type=? AND created_at >= ? ORDER BY seq DESC LIMIT 1" not in src
