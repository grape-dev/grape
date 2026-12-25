"""Issue #6767：错误日志问题签名指纹库（`grape_t_obs_log_signatures`）。

钉住验收里的三件事：
1. 同族不同 trace_id/uuid/runtime_id/URL/数字 → 同一 signature，不同错误码不合并；
2. 新 signature 首窗进入新建候选，回写映射后同族只累计复发、不再新建；
3. 某族计数超基线阈值触发突增告警，且每轮输出「跳过/新建/告警」自证统计。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import log_signatures as ls


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(f"DELETE FROM {ls.TABLE}")
        db.commit()


def _row(signature):
    return ls.lookup(signature)


class TestNormalize:
    def test_same_family_across_instance_values(self):
        a = ("ENGINE_MISCONFIGURED no_api_key gateway=opengw runtime_id=41 "
             "trace_id=abc-123 url=https://gw/x?q=1 at 2026-12-14T15:59:03+08:00")
        b = ("ENGINE_MISCONFIGURED no_api_key gateway=opengw runtime_id=99 "
             "trace_id=def-456 url=https://gw/y?q=2 at 2026-12-14T16:01:47+08:00")
        assert ls.normalize_message(a) == ls.normalize_message(b)

    def test_distinct_error_codes_stay_apart(self):
        a = ls.normalize_message("ENGINE_MISCONFIGURED no_api_key")
        b = ls.normalize_message("PROMPT_GUARD no_business_api")
        assert a != b
        assert "ENGINE_MISCONFIGURED" in a and "PROMPT_GUARD" in b

    def test_uuid_and_hex_collapse(self):
        msg = ("failed task=9f1c1e2a-7b3c-4d5e-8f90-123456789abc "
               "sha=deadbeefdeadbeefdeadbeef")
        sig = ls.normalize_message(msg)
        assert "9f1c1e2a" not in sig and "deadbeef" not in sig
        assert "<uuid>" in sig and "<hex>" in sig

    def test_empty_message(self):
        assert ls.normalize_message("   ") == "unknown"

    def test_component_prefix_kept(self):
        sig = ls.signature_for("grape-worker", "db_lock timeout runtime_id=8")
        assert sig.startswith("grape-worker|")
        assert "runtime_id=<id>" in sig

    def test_numeric_error_codes_stay_apart(self):
        a = ls.normalize_message("ERR_401 invalid token")
        b = ls.normalize_message("ERR_403 forbidden")
        assert a != b
        assert "ERR_401" in a and "ERR_403" in b

    def test_bare_path_and_query_collapse(self):
        a = ls.normalize_message("GET /api/v2/orders/123?token=abc failed")
        b = ls.normalize_message("GET /api/v2/orders/456?token=xyz failed")
        assert a == b
        assert "token" not in a


class TestWindowFlow:
    def setup_method(self):
        _clean()

    def teardown_method(self):
        _clean()

    def test_new_then_mapped_recurrence(self):
        sig = ls.signature_for("grape-worker", "db_lock acquire timeout")
        counts = {sig: 7}

        first = ls.record_window(counts, window_key="bucket:1")
        assert [i["signature"] for i in first["created"]] == [sig]
        assert first["stats"]["created"] == 1
        assert _row(sig)["issue_number"] == 0

        saved = ls.bind_issue(sig, 6711, source="patrol", updated_by="agent")
        assert saved["issue_number"] == 6711

        second = ls.record_window(counts, window_key="bucket:2")
        assert second["created"] == []
        assert [i["signature"] for i in second["skipped"]] == [sig]
        assert second["skipped"][0]["recur_count"] == 1
        assert _row(sig)["recur_count"] == 1

        third = ls.record_window(counts, window_key="bucket:3")
        assert third["skipped"][0]["recur_count"] == 2

    def test_same_window_is_idempotent(self):
        sig = ls.signature_for("grape-worker", "gateway 502 upstream")
        ls.record_window({sig: 3}, window_key="bucket:9")
        again = ls.record_window({sig: 3}, window_key="bucket:9")
        assert again["stats"]["created"] == 1
        assert [i["signature"] for i in again["created"]] == [sig]
        assert again["stats"]["families"] == 1
        row = _row(sig)
        assert row["recur_count"] == 0 and row["windows_seen"] == 1

    def test_spike_above_baseline(self):
        sig = ls.signature_for("grape-worker", "prompt_builder guard fail")
        ls.bind_issue(sig, 6610)
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute(
                f"UPDATE {ls.TABLE} SET baseline_rate=10, windows_seen=5,"
                f" last_window='bucket:old' WHERE signature=?", (sig,))
            db.commit()

        result = ls.record_window({sig: 40}, window_key="bucket:10")
        assert [i["signature"] for i in result["spikes"]] == [sig]
        assert result["stats"]["spike_alerts"] == 1
        assert result["stats"]["alerts"] >= 1

    def test_spike_on_second_window_after_bind(self):
        sig = ls.signature_for("grape-worker", "gateway 503 upstream")
        ls.bind_issue(sig, 6611)
        first = ls.record_window({sig: 5}, window_key="bucket:20")
        assert first["spikes"] == []
        second = ls.record_window({sig: 40}, window_key="bucket:21")
        assert [i["signature"] for i in second["spikes"]] == [sig]
        assert second["stats"]["spike_alerts"] == 1

    def test_summary_reports_all_counts(self):
        mapped = ls.signature_for("grape-worker", "known family")
        new = ls.signature_for("grape-worker", "brand new family")
        ls.bind_issue(mapped, 6700)
        result = ls.record_window({mapped: 2, new: 5}, window_key="bucket:11")
        assert result["summary"] == "跳过 1 族 / 新建 1 条 / 告警 0 条"
        assert result["stats"]["alerts"] == 0


class TestAggregateFromObsLog:
    def setup_method(self):
        _clean()
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute("DELETE FROM obs_log")
            db.commit()

    def teardown_method(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute("DELETE FROM obs_log")
            db.commit()
        _clean()

    def test_same_family_messages_aggregate_to_one_signature(self):
        now = "2026-12-14T15:30:00+00:00"
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            for i, msg in enumerate([
                "db_lock timeout runtime_id=1 trace_id=a1",
                "db_lock timeout runtime_id=2 trace_id=b2",
            ]):
                c.execute(
                    "INSERT INTO obs_log (dedup_key, ts, level, component, source,"
                    " trace_id, task_id, repo_key, runtime_id, msg, extra_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"k{i}", now, "ERROR", "grape-worker", "master",
                     "", "", "", 0, msg, ""))
            db.commit()

        counts = ls.aggregate_window("2026-12-14T15:00:00+00:00",
                                     "2026-12-14T16:00:00+00:00")
        assert list(counts.values()) == [2], counts
        result = ls.record_window(counts, window_key="bucket:agg")
        assert result["stats"]["fetched"] == 2
        assert result["stats"]["created"] == 1