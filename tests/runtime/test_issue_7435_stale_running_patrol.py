# -*- coding: utf-8 -*-
"""Issue #7435：并发 running 巡检剔除系统留痕事件 + 单条在途超时巡检。

回归背景（现网实测）：``runtime_retry`` / ``runtime_stalled`` 等留痕行由
``stall_observe.record_observability_timeline`` 写入，status 同样是 running，
按 ``(repo, issue, agent)`` 裸计数就把「执行事件 + 它自己的一条重派留痕」判成
并发重叠，1 小时 37 条误报；而真正的单条 7 小时不收敛在途没有出口。
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.kernel.time_utils import db_now_str

REPO_KEY = "gitcode:org/7435-patrol"


def _utc_iso(offset_seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        for table in ("events", "event_skipped", "agent_tasks"):
            c.execute(f"DELETE FROM {table} WHERE repo_key LIKE ?", (REPO_KEY + "%",))
        db.commit()


@pytest.fixture(autouse=True)
def _isolated_rows():
    _clean()
    yield
    _clean()


def _insert_event(event_type="a2a_event", agent="coding", issue_id="#7435",
                  status="running", started_at=None, created_at=None,
                  actor="", source=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title,"
            " status, payload, actor, source, started_at, created_at)"
            " VALUES (?, ?, ?, ?, 't', ?, '{}', ?, ?, ?, ?)",
            (REPO_KEY, issue_id, event_type, agent, status, actor, source,
             started_at, created_at or db_now_str()))
        seq = c.lastrowid
        db.commit()
        return seq


def _insert_task(event_seq, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq,"
            " status, prompt, repo_key, issue_id, agent_type)"
            " VALUES (?, 'sess', 0, ?, ?, 'p', ?, '#7435', 'coding')",
            (f"t-7435-{event_seq}-{status}", event_seq, status, REPO_KEY))
        db.commit()


def _skips(event_type):
    with db_lock:
        return db.cursor().execute(
            "SELECT detail FROM event_skipped WHERE repo_key=? AND event_type=?",
            (REPO_KEY, event_type)).fetchall()


def _insert_skip(event_type, reason, detail, issue_id="#7435"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail)"
            " VALUES (?, ?, ?, ?, ?)", (REPO_KEY, issue_id, event_type, reason, detail))
        db.commit()


def _set_status(seq, status):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status=? WHERE seq=?", (status, seq))
        db.commit()


def _event_row(seq):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result FROM events WHERE seq=?", (seq,)).fetchone()


class TestOverlapIgnoresSystemTrace:
    def test_execution_plus_trace_rows_do_not_alert(self):
        """执行事件 + 自身重派留痕 = 1 条执行事件，不得判并发重叠。"""
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        _insert_event(agent="coding", issue_id="#1")
        for _ in range(2):
            _insert_event(event_type="runtime_retry", agent="coding", issue_id="#1",
                          actor="grape-runtime", source="system")
        found = detect_concurrent_running_overlaps()
        assert [f for f in found if f["issue_id"] == "#1"] == [], found
        assert _skips("dispatch_overlap") == [], "纯轨迹组不得写审计行"

    def test_trace_only_pair_do_not_alert(self):
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        _insert_event(event_type="runtime_stalled", issue_id="#2",
                      actor="grape-runtime", source="system")
        _insert_event(event_type="runtime_blocked", issue_id="#2",
                      actor="grape-runtime", source="system")
        assert [f for f in detect_concurrent_running_overlaps()
                if f["issue_id"] == "#2"] == []
        assert _skips("dispatch_overlap") == []

    def test_non_trace_overlap_in_same_scan_still_alerted(self):
        """过滤不得误伤正例：同轮扫描里非轨迹重叠组照常告警+审计。"""
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        _insert_event(issue_id="#3")
        _insert_event(event_type="runtime_retry", issue_id="#3",
                      actor="grape-runtime", source="system")
        _insert_event(issue_id="#4")
        _insert_event(issue_id="#4")
        found = detect_concurrent_running_overlaps()
        mine = {f["issue_id"] for f in found if f["issue_id"] in ("#3", "#4")}
        assert mine == {"#4"}, found
        assert len(_skips("dispatch_overlap")) == 1


class TestOverlapMarker:
    def test_detail_carries_count_and_seqs_and_dedups(self):
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        first = _insert_event(issue_id="#5")
        second = _insert_event(issue_id="#5")
        detect_concurrent_running_overlaps()
        rows = _skips("dispatch_overlap")
        assert len(rows) == 1, rows
        detail = rows[0][0]
        assert "count=2" in detail and f"seqs=[{first},{second}]" in detail, detail
        detect_concurrent_running_overlaps()
        assert len(_skips("dispatch_overlap")) == 1, "窗内同形态重复扫描不得增行"

    def test_member_change_with_same_count_and_span_is_new_form(self):
        """同 count、同首尾、成员不同 = 新形态，须再留一条审计。"""
        from src.domains.runtime.event_store import detect_concurrent_running_overlaps

        seqs = [_insert_event(issue_id="#10") for _ in range(6)]
        _set_status(seqs[2], "failed")
        _set_status(seqs[4], "failed")
        detect_concurrent_running_overlaps()
        assert len(_skips("dispatch_overlap")) == 1, _skips("dispatch_overlap")
        _set_status(seqs[1], "failed")
        _set_status(seqs[2], "running")
        detect_concurrent_running_overlaps()
        assert len(_skips("dispatch_overlap")) == 2, _skips("dispatch_overlap")


class TestStaleRunningPatrol:
    def test_stale_running_without_task_alerted_and_reclaimed(self):
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#6", started_at=_utc_iso(-3 * 3600))
        found = detect_stale_running_events(threshold_seconds=7200)
        mine = [f for f in found if f["seq"] == seq]
        assert mine and mine[0]["reclaimed"] is True, found
        status, result = _event_row(seq)
        assert status == "failed", (status, result)
        assert "中断" in result
        assert len(_skips("stale_running")) == 1
        # 窗内重复扫描不重复刷审计
        detect_stale_running_events(threshold_seconds=7200)
        assert len(_skips("stale_running")) == 1

    def test_stale_running_with_active_task_kept(self):
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#7", started_at=_utc_iso(-3 * 3600))
        _insert_task(seq, status="running")
        assert [f for f in detect_stale_running_events(threshold_seconds=7200)
                if f["seq"] == seq] == []
        assert _event_row(seq)[0] == "running"
        assert _skips("stale_running") == []

    def test_fresh_running_not_touched(self):
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#8", started_at=_utc_iso(-60))
        assert [f for f in detect_stale_running_events(threshold_seconds=7200)
                if f["seq"] == seq] == []
        assert _event_row(seq)[0] == "running"

    def test_threshold_read_from_env(self, monkeypatch):
        from src.domains.runtime.event_store import detect_stale_running_events

        monkeypatch.setenv("GRAPE_STALE_RUNNING_SECONDS", "600")
        seq = _insert_event(issue_id="#9", started_at=_utc_iso(-1200))
        assert [f["seq"] for f in detect_stale_running_events()] == [seq]
        assert _event_row(seq)[0] == "failed"

    def test_elapsed_parsed_as_utc(self, monkeypatch):
        """审计 elapsed 按 UTC 解析 naive started_at（执行侧写 naive UTC）。

        MySQL 下把 naive 值当墙钟（CST）会让 elapsed 多算一个时区（约 8h）：
        用例强制 _db_backend()=mysql 复现该路径。
        """
        import src.kernel.time_utils as _tu
        from src.domains.runtime.event_store import detect_stale_running_events

        monkeypatch.setattr(_tu, "_db_backend", lambda: "mysql")
        naive_utc = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=3 * 3600)
        seq = _insert_event(issue_id="#16", started_at=naive_utc.isoformat())
        mine = [f for f in detect_stale_running_events(threshold_seconds=7200)
                if f["seq"] == seq]
        assert mine, mine
        assert 10000 < mine[0]["elapsed_seconds"] < 11600, mine[0]

    def test_lookback_shallower_than_threshold_still_scans(self):
        """回看窗浅于阈值时不得把候选全裁掉（created_at 早于阈值仍须命中）。"""
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#11", started_at=_utc_iso(-3 * 3600),
                            created_at=db_now_str(-3 * 3600))
        assert [f["seq"] for f in detect_stale_running_events(
            threshold_seconds=7200, lookback_seconds=600)] == [seq]

    def test_audit_dedup_does_not_block_recovery(self):
        """已审计但回收失败的事件下一轮仍须回收：去重只约束告警。"""
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#12", started_at=_utc_iso(-3 * 3600))
        _insert_skip("stale_running", "running_stale_timeout",
                     f"seq=[{seq}] agent=coding elapsed=10800s", issue_id="#12")
        assert [f["seq"] for f in detect_stale_running_events(threshold_seconds=7200)] == []
        assert _event_row(seq)[0] == "failed", "窗内已审计不得挡住回收"
        assert len(_skips("stale_running")) == 1

    def test_recovery_failure_not_re_alerted_next_round(self, monkeypatch):
        """首轮告警后事件仍在 running（回收失败）→ 下一轮不重复告警。

        候选两轮都在（事件未被回收）：若去掉 stale 去重，第二轮会再留一条审计，
        本用例变红——与「回收后候选为空」的路径区分开。
        """
        from src.domains.runtime.engine import cleanup
        from src.domains.runtime.event_store import detect_stale_running_events

        seq = _insert_event(issue_id="#13", started_at=_utc_iso(-3 * 3600))
        monkeypatch.setattr(cleanup, "recover_stale_running_events",
                            lambda seqs: 0)
        assert [f["seq"] for f in detect_stale_running_events(threshold_seconds=7200)] == [seq]
        assert len(_skips("stale_running")) == 1
        assert _event_row(seq)[0] == "running"
        detect_stale_running_events(threshold_seconds=7200)
        assert len(_skips("stale_running")) == 1, "回收失败的事件下一轮不得重复告警"

    def test_dead_event_beyond_full_live_page_still_scanned(self):
        """最老一页候选全部持有在途任务时，其后的判死事件仍须可达。

        窗口过滤在探活侧（Python 双轨判定进不了 SQL）：靠 keyset 翻页逐页探活，
        而不是把最老一页整窗截断后直接放弃。
        """
        from src.domains.runtime.event_store import detect_stale_running_events

        for i in range(2):
            seq_live = _insert_event(issue_id="#14", started_at=_utc_iso(-4 * 3600 + i))
            _insert_task(seq_live, status="running")
        seq_dead = _insert_event(issue_id="#15", started_at=_utc_iso(-3 * 3600))
        found = detect_stale_running_events(threshold_seconds=7200, scan_limit=2)
        assert [f["seq"] for f in found] == [seq_dead], found
        assert _event_row(seq_dead)[0] == "failed"
