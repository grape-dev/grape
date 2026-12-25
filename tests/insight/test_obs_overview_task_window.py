"""总览任务基集的时间窗粗筛：`since` 非空时排队中任务保留、窗口外终态任务被 SQL 粗筛掉。"""
import sqlite3
from contextlib import contextmanager

import src.domains.runtime.public as rp


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_tasks (id INT, status TEXT, repo_key TEXT, agent_type TEXT, "
        "created_at TEXT, started_at TEXT, completed_at TEXT)")
    rows = [
        (1, "success", "gitcode:o/r", "coding", "2026-12-24T00:00:00", "2026-12-24T00:01:00", "2026-12-24T01:00:00"),
        (2, "success", "gitcode:o/r", "coding", "2026-01-01T00:00:00", "2026-01-01T00:01:00", "2026-01-01T02:00:00"),
        (3, "queued",  "gitcode:o/r", "coding", "2026-01-01T00:00:00", "", None),
        (4, "running", "gitcode:o/r", "coding", "2026-01-01T00:00:00", "2026-01-01T00:01:00", None),
    ]
    conn.executemany("INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?)", rows)
    return conn


@contextmanager
def _cursor(conn):
    c = conn.cursor()
    try:
        yield c
    finally:
        c.close()


def test_since_keeps_window_rows_and_queued_tasks(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(rp, "_any_cursor", lambda write=False: _cursor(conn))
    try:
        ids = {r[0] for r in rp.obs_overview_task_rows_any(["gitcode:o/r"], since="2026-12-23")}
        assert ids == {1, 3}, ids
    finally:
        conn.close()


def test_empty_since_keeps_legacy_full_row_behavior(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(rp, "_any_cursor", lambda write=False: _cursor(conn))
    try:
        ids = {r[0] for r in rp.obs_overview_task_rows_any(["gitcode:o/r"])}
        assert ids == {1, 2, 3, 4}, ids
    finally:
        conn.close()


def test_since_mixed_cst_and_utc_iso_formats_keep_window_rows(monkeypatch):
    """MySQL 写 CST 墙钟 created_at、ISO UTC completed_at 混存时粗筛仍保留窗口内行。"""
    conn = _conn()
    conn.executemany("INSERT INTO agent_tasks VALUES (?,?,?,?,?,?,?)", [
        (5, "success", "gitcode:o/r", "coding",
         "2026-12-24 11:00:00", "2026-12-24 11:01:00", "2026-12-24T03:30:00+00:00"),
        (6, "success", "gitcode:o/r", "coding",
         "2026-12-23 20:00:00", "", "2026-12-24T02:00:00+00:00"),
        (7, "success", "gitcode:o/r", "coding",
         "2026-12-22 08:00:00", "", "2026-12-22T01:00:00+00:00"),
        (8, "queued", "gitcode:o/r", "coding", "2026-12-22 08:00:00", "", None),
        (9, "success", "gitcode:o/r", "coding",
         "2026-12-23 17:59:59", "", "2026-12-22T23:00:00+00:00"),
    ])
    monkeypatch.setattr(rp, "_any_cursor", lambda write=False: _cursor(conn))
    try:
        ids = {r[0] for r in rp.obs_overview_task_rows_any(
            ["gitcode:o/r"], since="2026-12-23 18:00:00")}
        assert ids == {1, 3, 5, 6, 8}, ids
    finally:
        conn.close()
