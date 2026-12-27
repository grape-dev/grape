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

        assert str(logs_dir / "inproc.log") not in files
        assert os.path.join(str(tmp_path), "worker.log") in files
