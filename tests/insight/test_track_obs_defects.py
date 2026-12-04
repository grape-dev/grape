"""obs-track 收数模块 5 个缺陷的回归（外部审阅 P0-1/P0-2/P0-3/P1-1/P1-2）。

每条都按 TASK 的验收口径断言，不测实现细节：

- P0-1 同一 (day, reason, name) 连触发 3 次 → cnt 恰好 3；跨天各记各的
- P0-2 事件行带 node_kind；未命中归 other 且 dim_node 留原值
- P0-3 灌 6 万个不同 IP → 限流字典不超过上限；过期状态可被清理
- P1-1 队列 ≥80% → 响应体 sampled=true 且 dropped>0
- P1-2 ts=1999 → 落库 day 是今天，并记一次 clock_skew
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.migrations.track_obs_tables import ensure_track_tables  # noqa: E402
from src.domains.insight.track import routes, store  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

META = {"app_id": "grape-dsh", "app_version": "0.0.0", "channel": "test",
        "device_id": "dev-test", "session_id": "sess-test"}


def _col(name: str) -> int:
    """按 _INSERT_SQL 的列序取下标（列序与 build_row 的约定）。"""
    cols = store._INSERT_SQL.split("(", 1)[1].split(")", 1)[0]
    names = [c.strip() for c in cols.split(",")]
    # id 由 writer 用 uuid 补在最前，build_row 不返回它 → 下标要减 1
    return names.index(name) - (1 if names and names[0] == "id" else 0)


def _row_int(sql: str, args: tuple) -> int:
    with db_lock:
        r = db.execute(sql, args).fetchone()
    return int(r[0] or 0) if r else 0


@pytest.fixture(scope="module", autouse=True)
def _schema():
    ensure_track_tables()


# ── P0-1 拒收台账必须累加 ───────────────────────────────────────
def test_reject_counter_accumulates():
    day, name = "2099-01-01", "test.evt.p01"
    with db_lock:
        db.execute("DELETE FROM grape_t_obs_track_ingest_reject WHERE day LIKE '2099-%' OR event_name LIKE 'test.%'")
        db.commit()

    for _ in range(3):
        store.record_rejects(day, [("unknown_event", name)])

    assert _row_int(
        "SELECT cnt FROM grape_t_obs_track_ingest_reject WHERE day=? AND reason=? AND event_name=?",
        (day, "unknown_event", name),
    ) == 3

    # 跨天各记各的
    store.record_rejects("2099-01-02", [("unknown_event", name)])
    assert _row_int(
        "SELECT cnt FROM grape_t_obs_track_ingest_reject WHERE day=? AND reason=? AND event_name=?",
        ("2099-01-02", "unknown_event", name),
    ) == 1


def test_reject_writes_are_committed():
    """没有 commit 的写在本连接 rollback 后必须消失——防止「无异常、行不存在」型漏修。"""
    day, name = "2099-01-03", "test.evt.commit"
    store.record_rejects(day, [("unknown_event", name)])
    with db_lock:
        db.rollback()          # 未提交的事务会被丢弃；已提交的不受影响
    assert _row_int(
        "SELECT cnt FROM grape_t_obs_track_ingest_reject WHERE day=? AND reason=? AND event_name=?",
        (day, "unknown_event", name),
    ) == 1


# ── P0-2 node_kind 落地 ────────────────────────────────────────
def _evt(name: str, props: dict, ts: int = 0) -> dict:
    return {"event_id": f"test-{name}-{time.time_ns()}", "name": name, "type": "action",
            "client_ts": ts or int(time.time() * 1000), "page_id": "", "props": props}


def test_node_kind_written_to_event_row():
    row = store.build_row(_evt("takeover.start", {"node": "coding"}), META)
    assert row[_col("node_kind")] == "coding"

    raw = "自定义节点"
    row2 = store.build_row(_evt("takeover.start", {"node": raw}), META)
    assert row2[_col("node_kind")] == "other"
    assert _row_int(
        "SELECT COUNT(*) FROM grape_t_obs_track_dim_node WHERE app_id=? AND raw_node=? AND node_kind='other'",
        ("grape-dsh", raw[:64]),
    ) == 1

    # 原值仍完整留在 props_json（只进不查，但不删）
    assert raw in row2[_col("props_json")]


def test_node_kind_empty_when_no_node():
    row = store.build_row(_evt("issue.create.submit", {"mode": "plain"}), META)
    assert row[_col("node_kind")] == ""


# ── 字段注释（202611300012）────────────────────────────────────
def test_every_track_column_has_comment():
    """7 张表的每一列都必须在单一来源里带注释（MySQL 可读；SQLite 由 _strip_column_comments 剥离）。"""
    from src.domains.insight.track import ddl as track_ddl

    comments = track_ddl.column_comments()
    for table, ddl in track_ddl.OBS_TRACK_DDL_LIST:
        assert "COMMENT" not in ddl.upper(), f"{table} 的 DDL 在 SQLite 后端不应保留 COMMENT"
        assert comments[table], f"{table} 没解析出任何列注释"
        assert len(comments[table]) >= 4


def test_mysql_form_keeps_comments():
    """MySQL 形态必须保留列注释，否则上线后库里的字段含义又变回空白。"""
    from src.domains.insight.track import ddl as track_ddl

    for raw in (
        track_ddl._OBS_TRACK_EVENT_DDL_MYSQL,
        track_ddl._OBS_TRACK_UV_DAY_DDL_MYSQL,
        track_ddl._OBS_TRACK_ROLLUP_DDL_MYSQL,
        track_ddl._OBS_TRACK_DIM_REPO_DDL_MYSQL,
        track_ddl._OBS_TRACK_DIM_NODE_DDL_MYSQL,
        track_ddl._OBS_TRACK_EVENT_CATALOG_DDL_MYSQL,
        track_ddl._OBS_TRACK_INGEST_REJECT_DDL_MYSQL,
    ):
        assert "COMMENT '" in raw


# ── P0-3 限流状态有界 + 可清理 ─────────────────────────────────
def test_limit_state_bounded_and_sweepable():
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = time.time()          # 本用例内不触发自动清理，专测上限

    for i in range(routes._MAX_KEYS + 200):
        routes._allow(f"ip:10.0.{i // 65536}.{i % 65536}", 600)
    assert len(routes._buckets) <= routes._MAX_KEYS, "限流字典超过硬上限"

    # 过期桶/跨天 device 记录必须被清掉
    now = time.time()
    from collections import deque
    routes._buckets["ip:stale"] = deque([now - routes._WINDOW - 5])
    routes._devices_daily["dev-old"] = "1999-01-01"
    routes._sweep(now)
    assert "ip:stale" not in routes._buckets
    assert "dev-old" not in routes._devices_daily


# ── P1-1 降采样必须告知客户端 ──────────────────────────────────
def test_downgrade_reports_dropped():
    events = [{"event_id": str(i)} for i in range(10)]
    kept, dropped = routes._downgrade(events, 0.85)
    assert len(kept) == 5 and dropped == 5
    kept2, dropped2 = routes._downgrade(events, 0.10)
    assert kept2 == events and dropped2 == 0


def test_collect_response_carries_sampled_flag(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u-test", "org_id": "o-test", "token": "grape_test",
    }
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.85)
    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)

    batch = [{"event_id": f"test-sample-{i}", "name": "grape.panel.live", "type": "pageview",
              "ts": int(time.time() * 1000), "page": {"id": "panel"}} for i in range(6)]
    resp = TestClient(app).post("/api/track/collect", json={
        "app": {"id": "grape-dsh", "version": "0.0.0"}, "batch": batch,
    })
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body.get("sampled") is True and body.get("dropped") == 3, body
    assert body.get("accepted") == 3


def test_collect_response_clean_when_not_pressured(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.deps import get_current_user_or_api_key

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": "u-test", "org_id": "o-test", "token": "grape_test",
    }
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.10)
    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)

    batch = [{"event_id": f"test-nosample-{i}", "name": "grape.panel.live", "type": "pageview",
              "ts": int(time.time() * 1000), "page": {"id": "panel"}} for i in range(2)]
    body = TestClient(app).post("/api/track/collect", json={
        "app": {"id": "grape-dsh", "version": "0.0.0"}, "batch": batch,
    }).json()
    assert "sampled" not in body and body.get("accepted") == 2


# ── P1-2 客户端时间戳钳制 ──────────────────────────────────────
def test_clock_skew_falls_back_to_server_day():
    today = store.local_day(0)
    before = _row_int(
        "SELECT cnt FROM grape_t_obs_track_ingest_reject WHERE day=? AND reason='clock_skew' AND event_name=?",
        (today, "takeover.start"),
    )

    old_ts = int(time.mktime(time.strptime("1999-01-01", "%Y-%m-%d"))) * 1000
    row = store.build_row(_evt("takeover.start", {"node": "coding"}, ts=old_ts), META)
    assert row[_col("day")] == today, "1999 年的 ts 不该把 day 写到 1999"
    assert abs(row[_col("client_ts")] / 1000 - time.time()) < 60

    after = _row_int(
        "SELECT cnt FROM grape_t_obs_track_ingest_reject WHERE day=? AND reason='clock_skew' AND event_name=?",
        (today, "takeover.start"),
    )
    assert after == before + 1, "时钟钳制必须记一次 clock_skew"


def test_normal_ts_not_flagged():
    row = store.build_row(_evt("takeover.start", {"node": "coding"},
                               ts=int(time.time() * 1000) - 60_000), META)
    assert row[_col("day")] == store.local_day(0)
    assert abs(row[_col("client_ts")] / 1000 - time.time()) < 300