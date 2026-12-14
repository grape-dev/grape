"""Issue #6708：opencode 共享状态库保留/回收与失败显式上报。

覆盖 Spec 验收：
- 按保留窗口回收过期会话及其子表（message/session_message/part/...），保留最近会话；
- 回收前备份，回收后 VACUUM/checkpoint，integrity 校验通过；
- 库体超阈值触发回收，阈值内不动；
- 回收失败返回结构化 reason（不抛、不静默），并有失败计数指标。
"""
import os
import sqlite3

from src.domains.runtime.engine import opencode_state_maintenance as m

NOW = 1_800_000_000.0
DAY = 86400.0


def _make_db(path, sessions, payload=8000):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, time_created REAL, time_updated REAL,
            time_archived REAL DEFAULT 0, title TEXT);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT,
            time_created REAL, time_updated REAL, data TEXT);
        CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT,
            type TEXT, seq INTEGER, time_created REAL, time_updated REAL, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
            time_created REAL, time_updated REAL, data TEXT);
        CREATE TABLE session_input (id TEXT PRIMARY KEY, session_id TEXT,
            prompt TEXT, time_created REAL);
        CREATE TABLE todo (session_id TEXT, content TEXT);
        CREATE TABLE session_share (session_id TEXT, id TEXT);
        """
    )
    for item in sessions:
        sid, last_ts = item[0], item[1]
        archived = item[2] if len(item) > 2 else 0
        conn.execute(
            "INSERT INTO session (id, time_created, time_updated, time_archived)"
            " VALUES (?,?,?,?)", (sid, last_ts, last_ts, archived))
        for i in range(3):
            mid = f"{sid}-m{i}"
            blob = "x" * payload
            conn.execute(
                "INSERT INTO message VALUES (?,?,?,?,?)",
                (mid, sid, last_ts, last_ts, blob))
            conn.execute(
                "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                (mid + "sm", sid, "assistant", i, last_ts, last_ts, blob))
            conn.execute(
                "INSERT INTO part VALUES (?,?,?,?,?,?)",
                (mid + "p", mid, sid, last_ts, last_ts, blob))
        conn.execute("INSERT INTO session_input VALUES (?,?,?,?)",
                     (sid + "si", sid, "p", last_ts))
        conn.execute("INSERT INTO todo VALUES (?,?)", (sid, "t"))
        conn.execute("INSERT INTO session_share VALUES (?,?)", (sid, sid + "sh"))
    conn.commit()
    conn.close()


def _ids(path, table):
    conn = sqlite3.connect(str(path))
    try:
        return {str(r[0]) for r in conn.execute(f"SELECT {'id' if table=='session' else 'session_id'} FROM {table}").fetchall()}
    finally:
        conn.close()


def _six_sessions():
    return [
        ("s_old40", NOW - 40 * DAY),
        ("s_old30", NOW - 30 * DAY),
        ("s_old20", NOW - 20 * DAY),
        ("s_rec3", NOW - 3 * DAY),
        ("s_rec1", NOW - 1 * DAY),
        ("s_new", NOW - 3600),
    ]


class TestPrune:
    def test_retention_prunes_old_sessions_and_children(self, tmp_path):
        db = tmp_path / "opencode.db"
        _make_db(db, _six_sessions())
        before = m.db_size_bytes(str(db))
        res = m.prune_and_vacuum(
            str(db), retention_days=7, min_sessions=2,
            target_bytes=100 * 1024 * 1024, now=NOW,
            backup_dir=str(tmp_path / "backups"))
        assert res.result == m._RESULT_OK, res.to_dict()
        assert res.pruned_sessions == 3
        # 3 个过期会话 × 3 条消息 × (message + session_message) = 18 行
        assert res.pruned_messages == 18
        assert res.after_bytes <= before
        assert res.backup_path and os.path.isfile(res.backup_path)
        assert res.integrity_after == "ok"
        assert _ids(str(db), "session") == {"s_rec3", "s_rec1", "s_new"}
        # 子表不得残留已删会话的孤儿行
        for table in ("message", "session_message", "part", "session_input",
                      "todo", "session_share"):
            assert not (_ids(str(db), table) & {"s_old40", "s_old30", "s_old20"})

    def test_min_sessions_protects_recent(self, tmp_path):
        db = tmp_path / "opencode.db"
        _make_db(db, _six_sessions())
        res = m.prune_and_vacuum(
            str(db), retention_days=0, min_sessions=2,
            target_bytes=100 * 1024 * 1024, now=NOW,
            backup_dir=str(tmp_path / "backups"))
        assert res.result == m._RESULT_OK
        remaining = _ids(str(db), "session")
        assert {"s_new", "s_rec1"} <= remaining


class TestThresholdAndFailure:
    def test_below_threshold_does_not_touch_db(self, tmp_path):
        db = tmp_path / "opencode.db"
        _make_db(db, _six_sessions())
        m.reset_metrics()
        out = m.check_state_db_size(str(db), threshold_mb=10_000, now=NOW)
        assert out.before_bytes == out.after_bytes
        assert out.result == m._RESULT_SKIPPED
        assert len(_ids(str(db), "session")) == 6
        assert m.metrics_snapshot(str(db))["opencode_state_db_cleanup_failed_total"] == 0

    def test_corrupt_db_reports_structured_failure(self, tmp_path, caplog):
        import logging
        db = tmp_path / "opencode.db"
        db.write_bytes(b"not a sqlite database" * 64)
        m.reset_metrics()
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            out = m.check_state_db_size(
                str(db), threshold_mb=0.0001, force=True, now=NOW,
                backup_dir=str(tmp_path / "backups"))
        assert out.result == m._RESULT_FAILED
        assert out.reason in ("integrity_before_failed", "open_failed")
        assert out.error
        assert m.metrics_snapshot(str(db))["opencode_state_db_cleanup_failed_total"] >= 1
        # Spec「不静默」：失败必须落告警行本身（含结构化 metric 标签），不能只测返回值。
        warning = [r for r in caplog.records if "OPENCODE_STATE_DB_CLEANUP_FAILED" in r.getMessage()]
        assert warning, "回收失败必须输出 OPENCODE_STATE_DB_CLEANUP_FAILED 告警行"
        assert "metric=grape_opencode_state_db_cleanup_failed_total" in warning[0].getMessage()

    def test_forced_reclaim_still_over_threshold_reports_warning(self, tmp_path, caplog):
        import logging
        db = tmp_path / "opencode.db"
        # 6 个近期会话全部活跃：强制轮也删不动 → 回收成功但体积仍超阈值。
        sessions = [(f"s{i}", NOW - 3600) for i in range(6)]
        _make_db(db, sessions)
        m.reset_metrics()
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            out = m.check_state_db_size(
                str(db), threshold_mb=0.0001, force=True, now=NOW,
                backup_dir=str(tmp_path / "backups"))
        assert out.result == m._RESULT_OK
        assert out.reason == "still_over_threshold"
        warning = [r for r in caplog.records
                   if "OPENCODE_STATE_DB_STILL_OVER_THRESHOLD" in r.getMessage()]
        assert warning, "回收后仍超阈值必须显式告警，不得伪装成已恢复"
        assert "metric=grape_opencode_state_db_total_bytes" in warning[0].getMessage()

    def test_metrics_snapshot_db_vs_total_naming(self, tmp_path):
        db = tmp_path / "opencode.db"
        _make_db(db, _six_sessions())
        fake_wal = db.parent / "opencode.db-wal"
        fake_wal.write_bytes(b"w" * 4096)
        db_bytes = os.path.getsize(db)
        m.reset_metrics()
        snap = m.metrics_snapshot(str(db))
        # *_bytes = 主库文件；*_total_bytes = 主库 + WAL 合计。
        assert snap["opencode_state_db_bytes"] == db_bytes
        assert snap["opencode_state_db_wal_bytes"] == 4096
        assert snap["opencode_state_db_total_bytes"] == db_bytes + 4096