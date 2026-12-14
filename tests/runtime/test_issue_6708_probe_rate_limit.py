"""Issue #6708：探活失败按 host+engine+reason 归因与限流。

覆盖 Spec 验收：
- 盘满/磁盘 I/O 失败文案归一为可归因 reason（enospc / disk_io_error）；
- 同 host+engine+reason 在观察窗口内只完整告警一次，后续只累计计数（不重复刷同一条 WARNING）。
"""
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
        # eio 只按独立 token 匹配：文案里嵌着 e/i/o 连写的无关词不得误归磁盘错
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
        assert second is False                       # 冷却窗口内不重复整条 WARNING
        # 公开观测面：被折叠条目计入 snapshot 的 suppressed 计数，不直读私有态。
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