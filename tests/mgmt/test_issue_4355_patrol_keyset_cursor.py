from __future__ import annotations

import sqlite3
import threading
from unittest.mock import patch

import pytest

import src.kernel.session_manager as _sm
from src.api import patrol as patrol_mod
from src.domains.runtime import public as rt_pub

from patrol_fakes import FakeDb

CUTOFF = "2026-11-20T00:00:00+00:00"

_RUNTIME_CFG = {"lookback_mode": "runtime", "confirm_minutes": 10,
                "interval_seconds": 300, "compensate_enabled": False}


def _no_hint(*_a, **_k):
    return False


def _yes_hint(*_a, **_k):
    return True



def test_completed_page_sql_uses_composite_cursor_and_index_order():
    sql = rt_pub.named_query_sql("tasks_completed_page_cutoff")
    assert "status='completed'" in sql
    assert "completed_at > ?" in sql, "窗口下界谓词必须保留（防退化为全历史扫描）"
    assert "completed_at = ?" in sql and "id > ?" in sql, \
        "游标必须是 (completed_at, id) 复合二元组"
    assert "ORDER BY completed_at, id" in sql, "排序必须与联合索引列序一致（消除 filesort）"
    assert "ORDER BY id LIMIT" not in sql, "旧 `ORDER BY id` 排序是 PRIMARY 区间扫描的根因"


def test_probe_sql_shares_window_predicate_and_is_bounded():
    probe = rt_pub.named_query_sql("tasks_probe_completed_cutoff")
    page = rt_pub.named_query_sql("tasks_completed_page_cutoff")
    assert "status='completed'" in probe and "completed_at > ?" in probe
    assert "ORDER BY" not in probe, "探针不得排序（存在性判定不需要，MySQL 下等于整窗 filesort）"
    assert "LIMIT 1" in probe, "探针必须是有界 LIMIT 1"
    for token in ("status='completed'", "completed_at > ?", "ORDER BY completed_at, id"):
        assert token in page, f"分页形态漂移: 分页缺 {token}"


def test_audit_branch_keeps_id_keyset_semantics():
    sql = rt_pub.named_query_sql("tasks_completed_page_all")
    assert "completed_at > ?" not in sql and "id > ?" in sql and "ORDER BY id" in sql



def test_mysql_dialect_injects_force_index_and_sqlite_does_not():
    names = ("tasks_completed_page_cutoff", "tasks_probe_completed_cutoff")
    with patch.object(_sm, "_is_mysql_backend", _yes_hint):
        for name in names:
            sql = rt_pub.named_query_sql(name)
            assert "FROM agent_tasks FORCE INDEX (idx_tasks_status_completed_id)" in sql, \
                f"{name} 在 MySQL 方言下必须固定走联合索引（防优化器翻回 PRIMARY）"
    with patch.object(_sm, "_is_mysql_backend", _no_hint):
        for name in names:
            sql = rt_pub.named_query_sql(name)
            assert "FORCE INDEX" not in sql, \
                f"{name} 在 SQLite 方言下不得携带 index hint（SQLite 无该语法，会 1064/语法错）"



@pytest.fixture()
def real_db(tmp_path):
    con = sqlite3.connect(str(tmp_path / "patrol4355.db"))
    con.execute(
        "CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, repo_key TEXT, "
        "issue_id TEXT, agent_type TEXT, status TEXT, completed_at TEXT)")
    con.execute("CREATE INDEX idx_tasks_status_completed_id "
                "ON agent_tasks(status, completed_at, id)")
    con.commit()
    try:
        with patch.object(_sm, "db", con), \
             patch.object(_sm, "db_lock", threading.Lock()), \
             patch.object(_sm, "_is_mysql_backend", _no_hint):
            yield con
    finally:
        con.close()


def _seed(con, rows):
    con.executemany(
        "INSERT INTO agent_tasks VALUES (?,?,?,?,?,?)",
        [(tid, "gitcode:x/r", "#4355", "coding", status, ts)
         for tid, ts, status in rows])
    con.commit()


def test_keyset_pages_cover_all_rows_exactly_once_across_same_timestamp(real_db):
    ts1, ts2 = "2026-11-20T00:00:01+00:00", "2026-11-20T00:00:02+00:00"
    _seed(real_db, [
        ("t-a", ts1, "completed"), ("t-b", ts1, "completed"), ("t-c", ts1, "completed"),
        ("t-d", ts2, "completed"),
        ("t-old", "2026-11-19T23:59:59+00:00", "completed"),
        ("t-edge", CUTOFF, "completed"),
        ("t-run", ts1, "running"),
    ])
    got = list(patrol_mod._iter_completed_tasks(CUTOFF, chunk=2))
    ids = [r[0] for r in got]
    assert ids == ["t-a", "t-b", "t-c", "t-d"], f"跨页覆盖错误: {ids}"
    assert len(ids) == len(set(ids)), "同一行不得重复产出"
    assert [r[4] for r in got] == [ts1, ts1, ts1, ts2], "产出必须按 (completed_at, id) 有序"


def test_explain_hits_composite_index_without_full_scan(real_db):
    for name, params in (("tasks_completed_page_cutoff", (CUTOFF, CUTOFF, CUTOFF, "", 500)),
                         ("tasks_probe_completed_cutoff", (CUTOFF,))):
        plan = " | ".join(str(col) for row in rt_pub.explain_named_query(name, params)
                          for col in row)
        assert "idx_tasks_status_completed_id" in plan, f"{name} 未走联合索引: {plan}"
        assert "SCAN agent_tasks" not in plan, f"{name} 退化为整表扫描: {plan}"
        assert "TEMP B-TREE" not in plan, f"{name} 仍需 filesort（排序与索引列序不一致）: {plan}"



def test_zero_candidate_probe_is_five_limit1_queries_with_timings():
    fake = FakeDb()
    timings: dict = {}
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()):
        hit = patrol_mod._scan_probe_has_candidates(CUTOFF, timings)
    assert hit is False
    selects = [sql for sql, _ in fake.executed]
    assert len(selects) == 5, f"零候选轮必须恰好 5 条探针，实际 {len(selects)}"
    assert all("LIMIT 1" in sql for sql in selects)
    assert all("ORDER BY" not in sql for sql in selects if "status='completed'" in sql), \
        "completed 探针不得排序"
    completed_params = [p for sql, p in fake.executed if "status='completed'" in sql]
    assert completed_params == [(CUTOFF,)], completed_params
    assert set(timings) == {"completed_cutoff", "running", "queued",
                            "unclaimed", "failed_dispatch"}, \
        f"五路探针逐路计时缺失: {sorted(timings)}"
    assert all(isinstance(v, int) and v >= 0 for v in timings.values())


def test_probe_hit_stops_timing_after_first_hit():
    fake = FakeDb([("FROM agent_tasks WHERE status='completed'",
                    [("t-hit", "gitcode:x/r", "#1", "coding", "completed", CUTOFF)])])
    timings: dict = {}
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()):
        assert patrol_mod._scan_probe_has_candidates(CUTOFF, timings) is True
    assert list(timings) == ["completed_cutoff"], f"命中后不得继续探: {timings}"
    assert len(fake.executed) == 1



class _LogRec:
    def __init__(self):
        self.infos = []
        self.warnings = []

    def info(self, msg):
        self.infos.append(msg)

    def warning(self, msg):
        self.warnings.append(msg)


def test_short_circuit_scan_logs_probe_phase_timings():
    fake = FakeDb()
    rec = _LogRec()
    with patch.object(patrol_mod, "log", rec), \
         patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)):
        patrol_mod.run_patrol_once("runtime")
    line = " ".join(rec.infos)
    assert "scan short-circuited" in line
    assert "phases=[" in line and "completed_cutoff=" in line, \
        f"短路轮必须带分查询计时（100s 归因入口）: {line}"


def test_full_scan_logs_per_phase_timings():
    rec = _LogRec()
    with patch.object(patrol_mod, "log", rec), \
         patch.object(_sm, "db", FakeDb()), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)), \
         patch.object(patrol_mod, "_scan_probe_has_candidates",
                      lambda c, *a, **k: True), \
         patch.object(patrol_mod, "_known_task_ids", lambda: set()), \
         patch.object(patrol_mod, "detect_broken_chains", lambda *a, **k: []), \
         patch.object(patrol_mod, "detect_zombies", lambda *a, **k: []), \
         patch.object(patrol_mod, "detect_dispatch_stalled", lambda *a, **k: []), \
         patch.object(patrol_mod, "insert_findings_batch", lambda *a, **k: 0), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda *a, **k: 0):
        patrol_mod.run_patrol_once("runtime")
    line = " ".join(rec.infos)
    assert "scan done" in line and "phases=[" in line
    for label in ("known_set", "broken_chain", "zombie", "dispatch_stalled",
                  "insert", "purge"):
        assert f"{label}=" in line, f"分段计时缺 {label}: {line}"


def test_slow_scan_warning_keeps_contract_and_appends_phases():
    rec = _LogRec()
    with patch.object(patrol_mod, "log", rec), \
         patch.object(_sm, "db", FakeDb()), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config", lambda: dict(_RUNTIME_CFG)), \
         patch.object(patrol_mod, "_SLOW_SCAN_WARN_MS", -1), \
         patch.object(patrol_mod, "_slow_scan_explain_samples", lambda: []):
        patrol_mod.run_patrol_once("runtime")
    assert any(w.startswith("[patrol] slow scan: duration=") for w in rec.warnings), \
        f"slow scan 告警本体必须保留: {rec.warnings}"
    assert any("phases=[" in w and "completed_cutoff=" in w for w in rec.warnings), \
        f"慢扫描必须输出分查询归因: {rec.warnings}"
