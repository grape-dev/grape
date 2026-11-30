"""claim 候选枚举移出 db_lock 的行为看护（2026-11-30）。

覆盖四件事：

1. ``_claim_candidates_fifo`` 只返回「同会话串行槽空闲」的候选，且保持 FIFO 顺序；
2. 分页枚举（页大小人为压到 2）与整页枚举结果一致——队首整段被串行槽挡住时
   不会漏掉排在页外的合格任务（旧实现是 SQL 反连接先过滤、不占名额）；
3. ``_session_serial_holder`` 能认出占槽兄弟（锁内复核用的就是这个判据）；
4. ``_session_serial_guard_sql`` 把 OR 合并拆成两条 NOT EXISTS 后语义不变
   （同一份数据下，SQL 反连接与 Python 过滤给出同一集合）。
"""
import datetime as _dt
import sqlite3
import threading

import pytest

from src.domains.runtime.engine import service as svc


def _now(offset: int = 0) -> str:
    base = _dt.datetime(2026, 11, 30, tzinfo=_dt.timezone.utc)
    return (base + _dt.timedelta(seconds=offset)).isoformat()


@pytest.fixture()
def rt_db(tmp_path, monkeypatch):
    """最小 agent_tasks 表 + 把 service._rt_db 指向它（claim 只依赖这一张表）。"""
    db_path = str(tmp_path / "claim.db")
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("""
        CREATE TABLE agent_tasks (
            id TEXT PRIMARY KEY,
            pool_tag TEXT DEFAULT '',
            runtime_id INTEGER DEFAULT 0,
            status TEXT DEFAULT 'queued',
            created_at TEXT,
            issue_session_id TEXT DEFAULT '',
            agent_session_id TEXT DEFAULT '',
            event_type TEXT DEFAULT ''
        )
    """)
    rows = [
        # id,        status,     pool_tag, issue_session, agent_session, created_at
        ("t_run1",   "running",  "all",  "S1", "",    _now(0)),
        ("t_q1",     "queued",   "all",  "S1", "",    _now(1)),   # 被 t_run1 挡
        ("t_q2",     "queued",   "all",  "S2", "",    _now(2)),   # 空闲
        ("t_q3",     "queued",   "all",  "S3", "",    _now(3)),   # 空闲
        ("t_run2",   "running",  "all",  "",   "AS1", _now(4)),
        ("t_q4",     "queued",   "all",  "",   "AS1", _now(5)),   # 被 t_run2 挡（空 issue_session 回退 agent_session）
        ("t_q5",     "queued",   "all",  "",   "AS2", _now(6)),   # 空闲
    ]
    conn.executemany(
        "INSERT INTO agent_tasks (id, status, pool_tag, issue_session_id, agent_session_id, created_at)"
        " VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    monkeypatch.setattr(svc, "_rt_db", conn)
    return conn


def test_fifo_only_returns_session_free_candidates(rt_db):
    got = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    assert got == ["t_q2", "t_q3", "t_q5"], got


def test_fifo_paging_does_not_starve_tail(rt_db, monkeypatch):
    """页大小压到 2：第一页里除了被挡的就是不够数，必须翻页才能拿到 t_q5。"""
    base = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    monkeypatch.setattr(svc, "_CLAIM_CANDIDATE_SCAN_LIMIT", 2)
    paged = svc._claim_candidates_fifo(rt_db.cursor(), "all", "global", "", "", "", 20)
    assert paged == base == ["t_q2", "t_q3", "t_q5"]


def test_session_serial_holder_matches_fifo_verdict(rt_db):
    c = rt_db.cursor()
    assert svc._session_serial_holder(c, "t_q1") == "t_run1"
    assert svc._session_serial_holder(c, "t_q4") == "t_run2"
    assert svc._session_serial_holder(c, "t_q2") == ""
    assert svc._session_serial_holder(c, "t_q5") == ""


def test_guard_sql_split_keeps_semantics(rt_db):
    """拆成两条 NOT EXISTS 后，SQL 反连接与 Python 过滤结果必须一致。"""
    c = rt_db.cursor()
    guard = svc._session_serial_guard_sql("agent_tasks", "a2")
    assert guard.count("NOT EXISTS") == 2, guard
    c.execute(
        "SELECT id FROM agent_tasks WHERE pool_tag!='' AND runtime_id=0"
        f" AND status='queued' AND {guard} ORDER BY created_at ASC")
    sql_ids = [r[0] for r in c.fetchall()]
    py_ids = svc._claim_candidates_fifo(c, "all", "global", "", "", "", 20)
    assert sql_ids == py_ids == ["t_q2", "t_q3", "t_q5"]


def test_lockfree_reads_go_through_safe_cursor(rt_db, monkeypatch):
    """审查 F-02 回归：锁外枚举必须走 _rt_read_ctx，不能直接复用进程主连接。

    8 个线程并发枚举，同时 1 个线程持 db_lock 开未提交事务。若枚举直接
    ``_rt_db.cursor()`` 读同一连接，单库/SQLite 拓扑会踩
    "cannot start a transaction within a transaction" / 读到中间态；
    走 ``_rt_read_ctx``（单库拓扑自动回落带锁路径）则零异常。
    """
    import threading as _th
    errs: list = []
    stop = _th.Event()

    def _writer():
        try:
            with svc.db_lock:
                rt_db.execute("BEGIN")
                rt_db.execute("UPDATE agent_tasks SET status='queued' WHERE id='t_q2'")
                _th.Event().wait(0.3)
                rt_db.rollback()
        except Exception as _e:  # noqa: BLE001
            errs.append(("writer", repr(_e)))
        finally:
            stop.set()

    def _reader():
        while not stop.is_set():
            try:
                with svc._rt_read_ctx() as c:
                    svc._claim_candidates_fifo(c, "all", "global", "", "", "", 5)
            except Exception as _e:  # noqa: BLE001
                errs.append(("reader", repr(_e)))
                return

    ths = [_th.Thread(target=_writer)] + [_th.Thread(target=_reader) for _ in range(8)]
    for th in ths:
        th.start()
    stop.wait(3)
    for th in ths:
        th.join(timeout=3)

    assert not errs, f"并发 claim 读出现异常: {errs[:3]}"
