"""收件箱扫描查询的游标与内存筛选回归（CS4-15）。

覆盖真实 SQLite 表：非命中行不阻断游标前进、命中行按 (created_at, id) 顺序返回、
翻页不重复不遗漏，且不再依赖对 event_header/payload 的前导通配 LIKE。
"""
from __future__ import annotations

from src.domains.runtime import webhook_inbox as wi

_REPO = "gitcode:test-scan/inbox"
_TOKENS = ("member", "rename", "renamed")


def _seed_rows():
    wi.ensure_webhook_inbox_table()
    conn = wi.db
    conn.execute("DELETE FROM grape_t_webhook_inbox WHERE repo_key=?", (_REPO,))
    rows = [
        ("scan-1", "Push Hook", "{}", "2026-12-25T08:00:00+00:00"),
        ("scan-2", "Membership Hook", "{}", "2026-12-25T08:00:01+00:00"),
        ("scan-3", "Push Hook", "{}", "2026-12-25T08:00:02+00:00"),
        ("scan-4", "Repository Hook", '{"action":"renamed"}', "2026-12-25T08:00:03+00:00"),
        ("scan-5", "Push Hook", "{}", "2026-12-25T08:00:04+00:00"),
    ]
    for rid, header, payload, created_at in rows:
        conn.execute(
            "INSERT INTO grape_t_webhook_inbox "
            "(id, repo_key, provider, delivery_id, event_header, payload, headers, "
            " status, attempts, max_attempts, next_attempt_at, last_error, "
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, _REPO, "gitcode", rid, header, payload, "{}",
             "consumed", 0, 5, "", "", created_at, created_at))
    conn.commit()


def teardown_function(_fn):
    conn = wi.db
    conn.execute("DELETE FROM grape_t_webhook_inbox WHERE repo_key=?", (_REPO,))
    conn.commit()


def test_scan_skips_non_matching_rows_and_advances_cursor():
    _seed_rows()
    first = wi.scan_inbox_events_after(tokens=_TOKENS, limit=1)
    assert [r["id"] for r in first["events"]] == ["scan-2"]
    assert first["cursor"] == ["2026-12-25T08:00:01+00:00", "scan-2"]
    assert first["has_more"] is True

    second = wi.scan_inbox_events_after(
        after_created_at=first["cursor"][0], after_id=first["cursor"][1],
        tokens=_TOKENS, limit=10)
    assert [r["id"] for r in second["events"]] == ["scan-4"]
    assert second["cursor"] == ["2026-12-25T08:00:04+00:00", "scan-5"]
    assert second["scanned"] == 3
    assert second["has_more"] is False

    third = wi.scan_inbox_events_after(
        after_created_at=second["cursor"][0], after_id=second["cursor"][1],
        tokens=_TOKENS, limit=10)
    assert third["events"] == []
    assert third["cursor"] == second["cursor"]


def test_scan_cursor_query_plan_seeks_created_id_index():
    _seed_rows()
    conn = wi.db
    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    try:
        wi.scan_inbox_events_after(
            after_created_at="2026-12-25T08:00:03+00:00", after_id="scan-4",
            tokens=_TOKENS, limit=10)
    finally:
        conn.set_trace_callback(None)
    queries = [s for s in traced
               if "FROM grape_t_webhook_inbox" in s and "SELECT id, repo_key" in s]
    assert queries, "scan did not issue inbox SELECT"
    plan = " ".join(str(row[-1]) for row in conn.execute(
        "EXPLAIN QUERY PLAN " + queries[-1]).fetchall())
    assert "SEARCH grape_t_webhook_inbox USING INDEX idx_webhook_inbox_created_id" in plan
    assert "SCAN " not in plan


def test_scan_returns_empty_cursor_advance_when_tail_has_no_match():
    _seed_rows()
    scan = wi.scan_inbox_events_after(
        after_created_at="2026-12-25T08:00:02+00:00", after_id="scan-3",
        tokens=("member",), limit=10)
    assert scan["events"] == []
    assert scan["cursor"] == ["2026-12-25T08:00:04+00:00", "scan-5"]
    assert scan["has_more"] is False