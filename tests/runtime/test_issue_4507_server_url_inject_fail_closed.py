import inspect
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BIZ = "https://api.grape.example.com:8081"
RT = "https://worker.grape.example.com:8083"


class TestEnsureTaskBusinessBaseEnv:

    def test_accepted_when_injected(self):
        from src.kernel.prompt_builder import ensure_task_business_base_env
        env = {"GRAPE_SERVER_URL": BIZ}
        ok, message = ensure_task_business_base_env(env)
        assert ok is True and message == ""
        assert env["GRAPE_SERVER_URL"] == BIZ

    def test_fallback_backfills_missing(self):
        from src.kernel.prompt_builder import ensure_task_business_base_env
        env = {}
        ok, message = ensure_task_business_base_env(env, fallback=RT, where="cloud_worker")
        assert ok is True and message == ""
        assert env["GRAPE_SERVER_URL"] == RT

    def test_fail_closed_when_missing(self):
        from src.kernel.prompt_builder import (
            ensure_task_business_base_env, SERVER_URL_MISSING_CODE,
        )
        env = {"RUNTIME_SERVER_URL": RT}
        ok, message = ensure_task_business_base_env(env, where="worker")
        assert ok is False
        assert SERVER_URL_MISSING_CODE in message
        assert "GRAPE_SERVER_URL" in message
        assert "localhost:8000" in message
        assert RT in message
        assert "GRAPE_SERVER_URL" not in env

    def test_local_worker_override_never_hits_guard(self):
        from src.kernel.prompt_builder import ensure_task_business_base_env
        from src.domains.runtime.engine.agent import _apply_local_worker_base_override
        env = {"RUNTIME_SERVER_URL": "http://127.0.0.1:8083"}
        task = {"server_url": "http://127.0.0.1:8083"}
        _apply_local_worker_base_override(env, task, "http://127.0.0.1:8083")
        ok, _ = ensure_task_business_base_env(env, where="worker")
        assert ok is True
        assert env["GRAPE_SERVER_URL"] == "http://127.0.0.1:8083"

    def test_resolve_task_server_env_carries_business_base(self):
        from unittest.mock import patch
        from src.kernel.prompt_builder import resolve_task_server_env
        with patch.multiple(
            "src.kernel.prompt_builder",
            _resolve_business_base=lambda *a, **k: (BIZ, "server_base_url"),
            _resolve_server_url=lambda runtime_id=0: RT,
        ), patch("src.domains.mgmt.user.db.get_task_service_api_url_explicit",
                 return_value=""), \
             patch("src.domains.mgmt.user.db.get_task_gateway_base_url", return_value=""):
            env = resolve_task_server_env(7)
        assert env["GRAPE_SERVER_URL"] == BIZ


class TestCallSitesWiredToSharedGuard:

    def test_cloud_worker_fail_closed_on_missing(self):
        from src.domains.runtime.engine import cloud_worker as cw
        src = inspect.getsource(cw._cloud_execute_task)
        assert "ensure_task_business_base_env" in src
        assert 'where="cloud_worker"' in src
        assert "SERVER_URL_MISSING" in src and "SERVER_URL_DEGRADED" in src
        assert "_svc_msg" in src and '"_error": _svc_msg' in src

    def test_worker_fail_closed_on_missing(self):
        from src.domains.runtime.engine import agent
        src = inspect.getsource(agent._execute_task_impl)
        assert "ensure_task_business_base_env" in src
        assert 'where="worker"' in src
        assert "_svc_msg" in src and '"_error": _svc_msg' in src

    def test_direct_fail_closed_on_remote_runtime(self):
        from src.domains.runtime.engine import direct_executor
        src = inspect.getsource(direct_executor._execute_agent_inner)
        assert "ensure_task_business_base_env" in src
        assert 'where="direct"' in src
        assert "if runtime_id:" in src
