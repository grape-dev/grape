"""autopilot_execution_activity 与 analysis_execution_state 的取数口径。

「分析中」的判定依赖执行台账的状态集、消息新鲜度与批量取数；口径写错会让在跑的
仓库显示成 failed，且不会有其它用例变红。
"""

import sqlite3
from contextlib import contextmanager

from src.domains.mgmt import org_repo_map
from src.domains.runtime import public as PUB


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE autopilot_executions (id INTEGER, task_id INTEGER, status TEXT,"
        " agent_task_id TEXT, created_at TEXT)")
    conn.execute(
        "CREATE TABLE task_messages (seq INTEGER, task_id TEXT, created_at TEXT)")
    conn.executemany(
        "INSERT INTO autopilot_executions VALUES (?,?,?,?,?)",
        [
            (1, 7, "running", "t_live", "2026-12-15T10:00:00+00:00"),
            (2, 7, "running", "t_silent", "2026-12-15T10:00:00+00:00"),
            (3, 7, "success", "t_done", "2026-12-15T10:00:00+00:00"),
            (4, 8, "dispatched", "", "2026-12-15T10:00:00+00:00"),
        ])
    conn.executemany(
        "INSERT INTO task_messages VALUES (?,?,?)",
        [(1, "t_live", "2026-12-15T10:05:00+00:00"),
         (2, "t_done", "2026-12-15T10:05:00+00:00")])
    conn.commit()
    return conn


def test_empty_input_skips_the_database(monkeypatch):
    calls = {"n": 0}

    @contextmanager
    def fake_cursor(write: bool = False):
        calls["n"] += 1
        yield _conn().cursor()

    monkeypatch.setattr(PUB, "_any_cursor", fake_cursor)
    assert PUB.autopilot_execution_activity([]) == {}
    assert calls["n"] == 0


def test_reports_claim_and_message_freshness(monkeypatch):
    @contextmanager
    def fake_cursor(write: bool = False):
        yield _conn().cursor()

    monkeypatch.setattr(PUB, "_any_cursor", fake_cursor)
    activity = PUB.autopilot_execution_activity([7, 8])

    live = {row["agent_task_id"]: row for row in activity[7]}
    assert set(live) == {"t_live", "t_silent"}, "已收尾的执行不进入活跃事实"
    assert live["t_live"]["latest_message_at"] == "2026-12-15T10:05:00+00:00"
    assert live["t_silent"]["latest_message_at"] == "", "无消息的执行保持空心跳"
    assert activity[8][0]["agent_task_id"] == ""


class _FakeCursor:
    def __init__(self, task_id):
        self.task_id = task_id

    def execute(self, _sql, _args):
        return self

    def fetchall(self):
        return [(self.task_id,)]


class _KeyedCursor:
    """只在 repo_key 命中时返回任务行，用来证明探测按仓库取数。"""

    def __init__(self, key, task_id):
        self.key = key
        self.task_id = task_id
        self.hit = False

    def execute(self, _sql, args):
        self.hit = str(args[0] or "") == self.key
        return self

    def fetchall(self):
        return [(self.task_id,)] if self.hit else []


def _patch_ctx(monkeypatch, activity):
    # analysis_execution_state 在函数内 import get_org / reader，补丁落在模块属性上。
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org", lambda _id: {
        "id": "org-1", "org_repo_key": "owner/org-repo"})

    @contextmanager
    def _reader(_domain):
        yield _FakeCursor(7)

    monkeypatch.setattr("src.kernel.bulk_read.reader", _reader)
    monkeypatch.setattr(PUB, "autopilot_execution_activity",
                        lambda _ids: activity)


def test_analysis_running_follows_heartbeat(monkeypatch):
    fresh = {7: [{"agent_task_id": "t_live", "created_at": "",
                  "latest_message_at": org_repo_map.datetime.now(
                      org_repo_map.timezone.utc).isoformat()}]}
    _patch_ctx(monkeypatch, fresh)
    assert org_repo_map.analysis_execution_state("org-1") == "live"

    stale = {7: [{"agent_task_id": "t_live", "created_at": "",
                  "latest_message_at": "2020-01-01T00:00:00+00:00"}]}
    _patch_ctx(monkeypatch, stale)
    assert org_repo_map.analysis_execution_state("org-1") == "stale"


def test_probe_failure_reports_unknown(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org", lambda _id: {
        "id": "org-1", "org_repo_key": "owner/org-repo"})

    @contextmanager
    def _reader(_domain):
        yield _FakeCursor(7)

    monkeypatch.setattr("src.kernel.bulk_read.reader", _reader)

    def _boom(_ids):
        raise RuntimeError("runtime ledger unavailable")

    monkeypatch.setattr(PUB, "autopilot_execution_activity", _boom)
    assert org_repo_map.analysis_execution_state("org-1") is None


def test_execution_state_probes_per_repo(monkeypatch):
    """执行信号按仓库探：组织主仓在跑不代表同组织其它仓库在跑。"""
    monkeypatch.setattr("src.domains.mgmt.user.org_db.get_org", lambda _id: {
        "id": "org-1", "org_repo_key": "owner/org-repo"})

    @contextmanager
    def _reader(_domain):
        yield _KeyedCursor("owner/org-repo", 7)

    monkeypatch.setattr("src.kernel.bulk_read.reader", _reader)
    monkeypatch.setattr(PUB, "autopilot_execution_activity",
                        lambda ids: {7: [{"agent_task_id": "t_live", "created_at": "",
                                          "latest_message_at": org_repo_map.datetime.now(
                                              org_repo_map.timezone.utc).isoformat()}]})
    assert org_repo_map.analysis_execution_state(
        "org-1", "owner/other-repo") == "none"
    assert org_repo_map.analysis_execution_state("org-1") == "live"
