from datetime import datetime, timedelta, timezone

import pytest

from src.domains.insight.observability import log_signatures as ls


def _delete_signatures(prefix: str):
    from src.kernel.db_registry import cursor_for
    with cursor_for("insight", write=True) as c:
        c.execute(f"DELETE FROM {ls.TABLE} WHERE signature LIKE ?", (prefix + "%",))


@pytest.fixture(autouse=True)
def _clean():
    ls.ensure_table()
    _delete_signatures("test|")
    yield
    _delete_signatures("test|")


def test_record_window_batches_new_and_existing_signatures():
    first = ls.record_window({"test|sig-a": 2, "test|sig-b": 5}, window_key="bucket:1")
    assert {x["signature"] for x in first["created"]} == {"test|sig-a", "test|sig-b"}
    second = ls.record_window({"test|sig-a": 4, "test|sig-b": 5}, window_key="bucket:2")
    assert second["pending"] and {x["signature"] for x in second["pending"]} == {
        "test|sig-a", "test|sig-b"}
    row_a = ls.lookup("test|sig-a")
    row_b = ls.lookup("test|sig-b")
    assert row_a["windows_seen"] == 2 and row_b["windows_seen"] == 2
    assert row_a["last_count"] == 4 and row_a["last_window"] == "bucket:2"
    ls.record_window({"test|sig-c": 3}, window_key="bucket:1")
    replay = ls.record_window({"test|sig-c": 3}, window_key="bucket:1")
    assert replay["created"] and replay["pending"] == []


def test_default_thresholds_report_spike_through_record_window():
    ls.record_window({"test|spike": 1}, window_key="bucket:1")
    ls.record_window({"test|spike": 1}, window_key="bucket:2")
    third = ls.record_window({"test|spike": 100}, window_key="bucket:3")
    assert any(x["signature"] == "test|spike" for x in third["spikes"])
    row = ls.lookup("test|spike")
    assert row["windows_seen"] == 3
    assert row["baseline_rate"] > 0


def test_cleanup_removes_stale_signatures_only():
    stale = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    ls.record_window({"test|old": 1, "test|fresh": 1}, window_key="bucket:1",
                     now=stale)
    from src.kernel.db_registry import cursor_for
    with cursor_for("insight", write=True) as c:
        c.execute(f"UPDATE {ls.TABLE} SET last_seen=? WHERE signature=?",
                  (fresh, "test|fresh"))
    assert ls.cleanup(days=14) >= 1
    assert ls.lookup("test|old") is None
    assert ls.lookup("test|fresh") is not None


def test_normalize_message_keeps_stable_signature():
    a = ls.normalize_message("request_id=abc123 at /api/issues/42 2026-12-26T01:02:03")
    b = ls.normalize_message("request_id=def456 at /api/issues/99 2026-12-27T04:05:06")
    assert a == b
    assert len(ls.signature_for("component", "x" * 500)) <= ls.MAX_SIGNATURE_LEN
