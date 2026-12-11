"""本批验收（2026-11-17 晚间增量）——功能契约：mock 数据驱动真实函数。

覆盖 #2925 的执行边界（并发 / deadline / 多仓 / 伪 id / events 兜底 / 写回护栏）
与 #2933 的 fail-open 契约（详见 issue 自带专测，此处只补跨特性面）。
未跟踪的验收文件，不提交。
"""
import os
import sqlite3
import sys
import threading
import time

import pytest

REPO = "/root/grape-oss"
sys.path.insert(0, REPO)

from src.domains.runtime.routes import pipeline as P
from src.domains.runtime.pipeline import event_pipeline as EP

REPO_KEY = "acme-org/demo-portal"


def _db(n=97, cols=True, repo_key=REPO_KEY):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    c = conn.cursor()
    ddl = ("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
           "issue_number INTEGER, title TEXT")
    ddl += ", title_fetched_at TEXT DEFAULT '')" if cols else ")"
    c.execute(ddl)
    for i in range(1, n + 1):
        c.execute("INSERT INTO issue (repo_key, issue_number, title) VALUES (?,?,?)",
                  (repo_key, i, "push"))
    conn.commit()
    return conn


def _stub(fn_title=None, sleep_s=0.0, track=None):
    def _vcs(rk, num, client=None, timeout=None):
        if track is not None:
            with track["lock"]:
                track["active"] += 1
                track["peak"] = max(track["peak"], track["active"])
                track["calls"].append(int(num))
        try:
            if sleep_s:
                time.sleep(sleep_s)
            title = fn_title(int(num), rk) if fn_title else ""
            return ("exists", {"title": title})
        finally:
            if track is not None:
                with track["lock"]:
                    track["active"] -= 1
    EP._vcs_get_issue = _vcs
    EP._resolve_issue_read_token = lambda rk: "tok"
    EP._build_issue_read_client = lambda rk, t: object()


def _title_map(conn):
    return {f"#{n}": t or "" for n, t in conn.cursor().execute(
        "SELECT issue_number, title FROM issue WHERE repo_key=?", (REPO_KEY,)).fetchall()}


_EP_ORIG = {k: getattr(EP, k) for k in
           ("_vcs_get_issue", "_resolve_issue_read_token", "_build_issue_read_client")}
_P_RT_DB_ORIG = P._rt_db


def _restore_module_state():
    """探针改了模块级桩/DB，必须还原，否则混批会污染 #2925 自带测试。"""
    for k, v in _EP_ORIG.items():
        setattr(EP, k, v)
    P._rt_db = _P_RT_DB_ORIG
    P._TITLE_NEG_CACHE.clear()
    P._TITLE_REAL_CACHE.clear()


@pytest.fixture(autouse=True)
def _clean():
    _restore_module_state()
    yield
    _restore_module_state()


def test_bounded_concurrency_respects_limit_and_parallelism():
    """并发上限生效且确实并行（不是退化成串行）。"""
    conn = _db(n=40)
    P._rt_db = conn
    track = {"lock": threading.Lock(), "active": 0, "peak": 0, "calls": []}
    _stub(lambda n, rk: "", sleep_s=0.08, track=track)
    os.environ["GRAPE_PIPELINE_TITLE_FETCH_CONCURRENCY"] = "8"
    t0 = time.monotonic()
    try:
        P._backfill_window_titles(REPO_KEY, [REPO_KEY], _title_map(conn),
                                  [f"#{i}" for i in range(1, 41)], {}, window_size=40)
    finally:
        os.environ.pop("GRAPE_PIPELINE_TITLE_FETCH_CONCURRENCY", None)
    elapsed = time.monotonic() - t0
    print(f"  40 条 × 80ms：峰值并发={track['peak']} 总耗时={elapsed:.2f}s")
    assert track["peak"] > 1, "没有并行"
    assert track["peak"] <= 8, "超过配置并发上限"
    assert elapsed < 40 * 0.08, "耗时等于串行"


def test_deadline_cuts_off_slow_upstream():
    """总 deadline 到点即返回，且不抛异常、不落负缓存（下次还会重试）。"""
    conn = _db(n=20)
    P._rt_db = conn
    _stub(lambda n, rk: "", sleep_s=3.0)
    os.environ["GRAPE_PIPELINE_TITLE_FETCH_DEADLINE"] = "0.5"
    t0 = time.monotonic()
    try:
        tm = P._backfill_window_titles(REPO_KEY, [REPO_KEY], _title_map(conn),
                                       [f"#{i}" for i in range(1, 21)], {}, window_size=20)
    finally:
        os.environ.pop("GRAPE_PIPELINE_TITLE_FETCH_DEADLINE", None)
    elapsed = time.monotonic() - t0
    marked = conn.cursor().execute(
        "SELECT COUNT(*) FROM issue WHERE title_fetched_at != ''").fetchone()[0]
    print(f"  上游 3s、deadline 0.5s → 返回耗时={elapsed:.2f}s 落标记={marked}")
    assert elapsed < 2.0, "deadline 没生效"
    assert marked < 20, "未真正外呼的条目不应全部落标记"


def test_multi_repo_same_number_does_not_cross_write():
    """多仓同号：各写各的 repo_key，不串仓。"""
    conn = sqlite3.connect(":memory:")
    c = conn.cursor()
    c.execute("CREATE TABLE issue (id INTEGER PRIMARY KEY, repo_key TEXT, "
              "issue_number INTEGER, title TEXT, title_fetched_at TEXT DEFAULT '')")
    c.executemany("INSERT INTO issue (repo_key, issue_number, title) VALUES (?,?,?)",
                  [("acme-org/alpha", 7, "push"), ("acme-org/beta", 7, "push")])
    conn.commit()
    P._rt_db = conn
    _stub(lambda n, rk: f"title-of-{rk.split('/')[-1]}")
    events = {"#7": [{"repo_key": "acme-org/alpha", "title": "push"}]}
    P._backfill_window_titles("acme-org/alpha", ["acme-org/alpha"], {"#7": "push"}, ["#7"],
                              events, window_size=1)
    rows = dict(conn.cursor().execute(
        "SELECT repo_key, title FROM issue WHERE issue_number=7").fetchall())
    print(f"  alpha={rows['acme-org/alpha']!r} beta={rows['acme-org/beta']!r}")
    assert rows["acme-org/alpha"] == "title-of-alpha"
    assert rows["acme-org/beta"] == "push", "串仓覆盖"
    conn.close()


def test_pseudo_ids_never_call_upstream():
    """PR 伪 id（#pr_*）与非数值 id 不参与外呼。"""
    conn = _db(n=3)
    P._rt_db = conn
    track = {"lock": threading.Lock(), "active": 0, "peak": 0, "calls": []}
    _stub(lambda n, rk: "x", track=track)
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], {}, ["#pr_123", "#abc", "#1"],
                              {}, window_size=3)
    print(f"  外呼编号={track['calls']}")
    assert track["calls"] == [1]
    conn.close()


def test_events_title_shortcut_skips_upstream():
    """events 表已有真标题 → 本地命中，0 外呼。"""
    conn = _db(n=3)
    P._rt_db = conn
    track = {"lock": threading.Lock(), "active": 0, "peak": 0, "calls": []}
    _stub(lambda n, rk: "api", track=track)
    events = {"#2": [{"repo_key": REPO_KEY, "title": "真标题来自事件"}]}
    tm = P._backfill_window_titles(REPO_KEY, [REPO_KEY], {"#2": "push"}, ["#2"],
                                   events, window_size=1)
    print(f"  外呼={track['calls']} 响应标题={tm.get('#2')!r}（事件标题由"
          f"_get_issue_pipeline 的 events 兜底填，不在本函数职责内）")
    assert track["calls"] == []
    conn.close()


def test_true_title_written_and_placeholder_never_written_back():
    """只写非占位标题；占位值/事件类型名不会被写回成「真标题」。"""
    conn = _db(n=3)
    # #1 库里是空标题（可被写回），上游返回的却是占位值 'push' → 必须仍为空
    conn.cursor().execute("UPDATE issue SET title='' WHERE issue_number=1")
    conn.commit()
    P._rt_db = conn
    _stub(lambda n, rk: "push" if n == 1 else "真实标题")
    tm = P._backfill_window_titles(REPO_KEY, [REPO_KEY], _title_map(conn),
                                   ["#1", "#2", "#3"], {}, window_size=3)
    rows = dict(conn.cursor().execute(
        "SELECT issue_number, title FROM issue").fetchall())
    print(f"  库内={rows} 响应={tm}")
    assert rows[1] == "", "占位标题被写回成真实标题"
    assert rows[2] == "真实标题" and tm["#2"] == "真实标题"
    conn.close()


def test_no_column_mode_still_converges_in_process():
    """无 title_fetched_at 列时闭环仍成立（进程内负缓存）。"""
    conn = _db(n=5, cols=False)
    P._rt_db = conn
    track = {"lock": threading.Lock(), "active": 0, "peak": 0, "calls": []}
    _stub(lambda n, rk: "", track=track)
    ids = [f"#{i}" for i in range(1, 6)]
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], {}, ids, {}, window_size=5)
    first = len(track["calls"])
    P._backfill_window_titles(REPO_KEY, [REPO_KEY], {}, ids, {}, window_size=5)
    print(f"  第一次={first} 第二次={len(track['calls']) - first}")
    assert first == 5 and len(track["calls"]) == 5
    conn.close()