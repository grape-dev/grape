import inspect
import os

import pytest


_SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")


def _read_src(rel_path):
    with open(os.path.join(_SRC_DIR, rel_path), encoding="utf-8") as f:
        return f.read()



class TestDispatchExceptionReleasesGuard:

    def test_t12_01_dispatch_try_except_exists(self):
        src = _read_src("api/event_pipeline.py")
        assert "try:" in src, "try block not found in event_pipeline"
        assert "except Exception as _de" in src or "except Exception" in src, \
            "except block not found for dispatch"
        assert "_fail_event(seq" in src, \
            "_fail_event should be called in except block to release guard"
        assert "dispatch exception" in src, \
            "dispatch exception log message not found"

    def test_dispatch_try_covers_enqueue_and_direct(self):
        src = _read_src("api/event_pipeline.py")
        marker = "dispatch 段包 try/except"
        marker_idx = src.find(marker)
        assert marker_idx > 0, "dispatch try/except marker not found"
        except_idx = src.find("except Exception as _de", marker_idx)
        assert except_idx > 0, "except block after dispatch try not found"
        try_block = src[marker_idx:except_idx]
        assert "_enqueue_pipeline_task" in try_block, \
            "try block should cover _enqueue_pipeline_task"
        assert "start_direct_agent" in try_block, \
            "try block should cover start_direct_agent"



class TestPurgeStaleEventGuardsTTL:

    def test_t12_02_ttl_30_minutes_not_6_hours(self):
        src = _read_src("api/event_store.py")
        assert "max_age_seconds: int = 1800" in src, \
            "purge_stale_event_guards default TTL should be 1800 (30min), not 21600 (6h)"
        assert "21600" not in src, \
            "old 6h TTL (21600) should not be in event_store.py"

    def test_ttl_documented_as_30min(self):
        src = _read_src("api/event_store.py")
        assert "30min" in src or "30 分钟" in src or "30 min" in src, \
            "TTL should be documented as 30min"



class TestNormalCompletionReleasesGuard:

    def test_t12_03_fail_event_calls_release_guard(self):
        event_store_src = _read_src("api/event_store.py")
        pipeline_src = _read_src("api/event_pipeline.py")

        assert "update_event_complete" in pipeline_src, \
            "_fail_event should call update_event_complete"
        assert "_release_guard_by_seq" in event_store_src, \
            "update_event_complete should call _release_guard_by_seq"
        assert "def _release_guard_by_seq" in event_store_src, \
            "_release_guard_by_seq function should exist"

    def test_existing_fail_paths_still_call_fail_event(self):
        src = _read_src("api/event_pipeline.py")
        assert '_fail_event(seq, "无可用引擎' in src, \
            "pick_engine failure should still call _fail_event"
        assert "_fail_event(seq, f\"场景绑定的引擎" in src, \
            "scene engines all offline should still call _fail_event"
