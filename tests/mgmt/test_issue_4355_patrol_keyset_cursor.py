"""Issue #4355：completed 窗 keyset 分页改 `(completed_at, id)` 复合游标 + 索引固定 + 分查询计时。

分层（与 test_patrol_unit.py / test_issue_3813_patrol_scan_cost.py 同款原则）：
- SQL 形状 / 探针形状一致 / MySQL 方言 hint / 计时插桩 —— 纯函数 + 脚本化 fake（seam = session_manager）。
- 跨页边界 / EXPLAIN 命中 —— **真实 SQLite 临时库**（把 session_manager.db 换成真连接，
  SQL 原样执行；不依赖共享测试库的历史数据，也不污染它）。

验收对齐（Issue #4355 Spec）：
- AC② `tasks_completed_page_cutoff` / `tasks_probe_completed_cutoff` 命中
  `idx_tasks_status_completed_id`，不再走整表/主键区间扫描；
- AC③ candidates=0 轮次仍是常量级 5 条 LIMIT 1 探针（计时容器不改变查询数）；
- AC④ 分查询计时（五路探针 + known_set/broken_chain/zombie/dispatch_stalled/insert/purge）；
- AC⑤ 复合游标不漏不重（同一 completed_at 跨页的边界行）。
"""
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


# ====== AC②/AC⑤ SQL 形状：复合游标 + 与联合索引列序一致的 ORDER BY ======

def test_completed_page_sql_uses_composite_cursor_and_index_order():
    # 分页语句：游标必须是 (completed_at, id) 二元组，排序与
    # idx_tasks_status_completed_id(status, completed_at, id) 列序一致；
    # 单 id 游标 + ORDER BY id 的旧形态（PRIMARY 区间扫描根因）不得回归。
    sql = rt_pub.named_query_sql("tasks_completed_page_cutoff")
    assert "status='completed'" in sql
    assert "completed_at > ?" in sql, "窗口下界谓词必须保留（防退化为全历史扫描）"
    assert "completed_at = ?" in sql and "id > ?" in sql, \
        "游标必须是 (completed_at, id) 复合二元组"
    assert "ORDER BY completed_at, id" in sql, "排序必须与联合索引列序一致（消除 filesort）"
    assert "ORDER BY id LIMIT" not in sql, "旧 `ORDER BY id` 排序是 PRIMARY 区间扫描的根因"


def test_probe_sql_shares_window_predicate_and_is_bounded():
    # 探针与分页同窗口谓词（Spec 决策「双路径同改」）：漏改 probe → candidates=0 轮仍慢。
    # 但探针**不得**带 ORDER BY（复审 Optional ④）：它只判「窗内有无候选」，排序对
    # 结论零信息量，却在 MySQL 前缀索引（sub_part=191）下等于把整窗 filesort 摊到
    # 每一轮（含零候选轮）的第一条探针上。
    probe = rt_pub.named_query_sql("tasks_probe_completed_cutoff")
    page = rt_pub.named_query_sql("tasks_completed_page_cutoff")
    assert "status='completed'" in probe and "completed_at > ?" in probe
    assert "ORDER BY" not in probe, "探针不得排序（存在性判定不需要，MySQL 下等于整窗 filesort）"
    assert "LIMIT 1" in probe, "探针必须是有界 LIMIT 1"
    for token in ("status='completed'", "completed_at > ?", "ORDER BY completed_at, id"):
        assert token in page, f"分页形态漂移: 分页缺 {token}"


def test_audit_branch_keeps_id_keyset_semantics():
    # audit 档（全历史无窗）不在本 Issue 范围：仍是 id 游标，防误改。
    sql = rt_pub.named_query_sql("tasks_completed_page_all")
    assert "completed_at > ?" not in sql and "id > ?" in sql and "ORDER BY id" in sql


# ====== MySQL 方言 FORCE INDEX 兜底（SQLite 不注入） ======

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


# ====== 真实 SQLite：复合游标跨页不漏不重 + EXPLAIN 命中索引 ======

@pytest.fixture()
def real_db(tmp_path):
    """独立 SQLite 库：agent_tasks 最小列 + 生产同款联合索引。"""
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
    # 同一 completed_at 的 3 行被 chunk=2 切到两页：次级键 id 必须继续推进，
    # 逐行恰好访问一次（不漏不重）；窗口边界行与非 completed 行不入选。
    ts1, ts2 = "2026-11-20T00:00:01+00:00", "2026-11-20T00:00:02+00:00"
    _seed(real_db, [
        ("t-a", ts1, "completed"), ("t-b", ts1, "completed"), ("t-c", ts1, "completed"),
        ("t-d", ts2, "completed"),
        ("t-old", "2026-11-19T23:59:59+00:00", "completed"),   # 早于窗口：不入选
        ("t-edge", CUTOFF, "completed"),                        # 恰在窗口下界：严格 > 排除
        ("t-run", ts1, "running"),                              # 非 completed：不入选
    ])
    got = list(patrol_mod._iter_completed_tasks(CUTOFF, chunk=2))
    ids = [r[0] for r in got]
    assert ids == ["t-a", "t-b", "t-c", "t-d"], f"跨页覆盖错误: {ids}"
    assert len(ids) == len(set(ids)), "同一行不得重复产出"
    assert [r[4] for r in got] == [ts1, ts1, ts1, ts2], "产出必须按 (completed_at, id) 有序"


def test_explain_hits_composite_index_without_full_scan(real_db):
    # AC②：EXPLAIN 命中 idx_tasks_status_completed_id，且不是整表扫描。
    for name, params in (("tasks_completed_page_cutoff", (CUTOFF, CUTOFF, CUTOFF, "", 500)),
                         ("tasks_probe_completed_cutoff", (CUTOFF,))):
        plan = " | ".join(str(col) for row in rt_pub.explain_named_query(name, params)
                          for col in row)
        assert "idx_tasks_status_completed_id" in plan, f"{name} 未走联合索引: {plan}"
        assert "SCAN agent_tasks" not in plan, f"{name} 退化为整表扫描: {plan}"
        assert "TEMP B-TREE" not in plan, f"{name} 仍需 filesort（排序与索引列序不一致）: {plan}"


# ====== AC③ 零候选轮：常量级 5 条 LIMIT 1 探针 + 计时容器 ======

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
    # completed 探针不带排序（复审 Optional ④）：存在性判定不需要顺序，MySQL 前缀
    # 索引下 ORDER BY 会把整窗 filesort 摊到每一轮。其余四路本就无排序。
    assert all("ORDER BY" not in sql for sql in selects if "status='completed'" in sql), \
        "completed 探针不得排序"
    # completed 探针绑定参数只剩窗口起点（原 (cutoff, '') 的 id 参数已随复合游标移除）
    completed_params = [p for sql, p in fake.executed if "status='completed'" in sql]
    assert completed_params == [(CUTOFF,)], completed_params
    assert set(timings) == {"completed_cutoff", "running", "queued",
                            "unclaimed", "failed_dispatch"}, \
        f"五路探针逐路计时缺失: {sorted(timings)}"
    assert all(isinstance(v, int) and v >= 0 for v in timings.values())


def test_probe_hit_stops_timing_after_first_hit():
    # cheap-first 命中即返回：后续路不执行也不计时（计时面不改变判定语义）。
    fake = FakeDb([("FROM agent_tasks WHERE status='completed'",
                    [("t-hit", "gitcode:x/r", "#1", "coding", "completed", CUTOFF)])])
    timings: dict = {}
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()):
        assert patrol_mod._scan_probe_has_candidates(CUTOFF, timings) is True
    assert list(timings) == ["completed_cutoff"], f"命中后不得继续探: {timings}"
    assert len(fake.executed) == 1


# ====== AC④ 分查询计时：短路轮与全量轮都输出 phases ======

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
    # S40 告警行本体逐字保留（Loki 口径），归因数据走紧随其后的独立告警行。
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
    # 归因口径：全量轮的 phases 走独立告警行；短路轮并入原告警行尾部（同一 timings 容器）。
    assert any("phases=[" in w and "completed_cutoff=" in w for w in rec.warnings), \
        f"慢扫描必须输出分查询归因: {rec.warnings}"
