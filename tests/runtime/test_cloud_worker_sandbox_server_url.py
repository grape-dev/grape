import os

import pytest


_SRC_GUARD = "CLOUD_WORKER_SANDBOX_SERVER_URL"


class TestSandboxServerUrlSplit:
    def test_source_guard_env_var(self):
        from src.domains.runtime.engine import cloud_worker as cw
        import inspect
        src = inspect.getsource(cw)
        assert _SRC_GUARD in src, "sandbox-side server URL override env must exist in cloud_worker"

    def test_priority_sandbox_override_first(self, monkeypatch):
        from src.domains.runtime.engine import cloud_worker as cw
        import inspect
        src = inspect.getsource(cw)
        assert "_cw_sandbox_server or _cw_server or _task_server" in src, \
            "priority must be: sandbox override > worker config > task server_url"
        monkeypatch.setenv("CLOUD_WORKER_SERVER_URL", "http://192.0.2.85:8080")
        monkeypatch.setenv("CLOUD_WORKER_SANDBOX_SERVER_URL", "http://203.0.113.10:8080")
        _cw_server = (os.environ.get("CLOUD_WORKER_SERVER_URL", "")
                      or os.environ.get("RUNTIME_SERVER_URL", ""))
        _cw_sandbox_server = os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")
        _task_server = "http://127.0.0.1:8083"
        eff = _cw_sandbox_server or _cw_server or _task_server
        assert eff == "http://203.0.113.10:8080"
        monkeypatch.delenv("CLOUD_WORKER_SANDBOX_SERVER_URL")
        eff2 = (os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")) or _cw_server or _task_server
        assert eff2 == "http://192.0.2.85:8080"
        monkeypatch.delenv("CLOUD_WORKER_SERVER_URL")
        eff3 = (os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")) or "" or _task_server
        assert eff3 == "http://127.0.0.1:8083"
