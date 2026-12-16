"""Issue #6708：copytruncate 扫描目标必须排除进程内 handler 持有的 ``LOG_DIR``。

``LOG_DIR`` 内的日志由 ``DailySizeRotatingFileHandler`` 持有滚动（offset 在进程
手里），copytruncate 会与 handler 滚动冲突 → ``_worker_log_files`` 一律排除；
``<repo>/data/worker.log`` 等重定向目标不受影响。
"""
import os

from src.domains.runtime.engine import cleanup


class TestWorkerLogFiles:
    def test_excludes_files_inside_log_dir(self, tmp_path, monkeypatch):
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "inproc.log").write_text("x")
        real_expanduser = os.path.expanduser
        monkeypatch.setattr(
            os.path, "expanduser",
            lambda p: str(logs_dir) if p == "~/grape-logs" else real_expanduser(p))
        monkeypatch.setattr(cleanup.config, "LOG_DIR", str(logs_dir))

        files = cleanup._worker_log_files()

        assert str(logs_dir / "inproc.log") not in files      # handler 持有 → 排除
        # 重定向目标（LOG_DIR 之外的 worker.log）不受排除影响，过滤是选择性的
        assert os.path.join(str(tmp_path), "worker.log") in files
