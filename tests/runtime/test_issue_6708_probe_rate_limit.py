from src.domains.runtime.engine import backend_health as bh


class TestClassify:
    def test_disk_io_and_enospc(self):
        assert bh.classify_probe_failure_reason(
            "ENGINE_BACKEND_DEGRADED disk I/O error") == "disk_io_error"
        assert bh.classify_probe_failure_reason(
            "OSError: [Errno 28] No space left on device") == "enospc"
        assert bh.classify_probe_failure_reason(
            "error: Disk quota exceeded") == "edquot"
        assert bh.classify_probe_failure_reason("model not found") == "other"
        assert bh.classify_probe_failure_reason("engine codeioserver timeout") == "other"
        assert bh.classify_probe_failure_reason("oserror code=eio") == "disk_io_error"


class TestRateLimit:
    def test_same_reason_warns_once_per_window(self):
        bh.reset_probe_warn_dedupe_for_tests()
        first = bh._emit_probe_warning(
            "warning", "ENGINE_BACKEND_DEGRADED", 1, "opencode",
            "disk I/O error", "reason=disk I/O error")
        second = bh._emit_probe_warning(
            "warning", "ENGINE_BACKEND_DEGRADED", 1, "opencode",
            "disk I/O error", "reason=disk I/O error")
        assert first is True
        assert second is False
        snap = bh.probe_failure_metrics_snapshot()
        assert '"disk_io_error": 2' in snap["probe_failure_reason_counts"]
        assert '"suppressed": 1' in snap["probe_failure_reason_counts"]

    def test_different_engine_not_suppressed(self):
        bh.reset_probe_warn_dedupe_for_tests()
        assert bh._emit_probe_warning(
            "warning", "ENGINE_BACKEND_DEGRADED", 1, "opencode",
            "No space left on device", "") is True
        assert bh._emit_probe_warning(
            "warning", "ENGINE_BACKEND_DEGRADED", 2, "hermes",
            "No space left on device", "") is True
