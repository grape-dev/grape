"""Issue #4507：worker 执行环境未注入 GRAPE_SERVER_URL 的 fail-closed 回归测试。

覆盖双分支：
- 已注入 / 可补齐：`ensure_task_business_base_env` 接受显式注入或 fallback 补齐，
  worker 内 `grape` CLI 免 `--base-url` 直接可用（base 非空）。
- 未注入：显式失败（错误码 server_url_missing + 可诊断文案），不静默回落
  http://localhost:8000。

并做源级守卫：cloud_worker（云沙箱）/ agent（本机 worker）/ direct_executor
（远程 runtime direct）三条执行路径都接线同一守卫，防双实现漂移。
"""
import inspect
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BIZ = "https://api.grape.example.com:8081"
RT = "https://worker.grape.example.com:8083"


class TestEnsureTaskBusinessBaseEnv:
    """守卫行为级：已注入 / fallback 补齐 / 未注入 fail-closed 三分支。"""

    def test_accepted_when_injected(self):
        from src.kernel.prompt_builder import ensure_task_business_base_env
        env = {"GRAPE_SERVER_URL": BIZ}
        ok, message = ensure_task_business_base_env(env)
        assert ok is True and message == ""
        assert env["GRAPE_SERVER_URL"] == BIZ

    def test_fallback_backfills_missing(self):
        """云沙箱 worker：worker 自身主控地址 / 任务 server_url 作为 fallback 补齐。"""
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
        # 可据此区分「注入缺失」与「服务故障」：文案含默认回落地址 + 处置建议 + 实际回连基址
        assert "localhost:8000" in message
        assert RT in message
        assert "GRAPE_SERVER_URL" not in env

    def test_local_worker_override_never_hits_guard(self):
        """本机/单地址 worker 覆盖后 GRAPE_SERVER_URL 非空，守卫不会误杀。"""
        from src.kernel.prompt_builder import ensure_task_business_base_env
        from src.domains.runtime.engine.agent import _apply_local_worker_base_override
        env = {"RUNTIME_SERVER_URL": "http://127.0.0.1:8083"}
        task = {"server_url": "http://127.0.0.1:8083"}
        _apply_local_worker_base_override(env, task, "http://127.0.0.1:8083")
        ok, _ = ensure_task_business_base_env(env, where="worker")
        assert ok is True
        assert env["GRAPE_SERVER_URL"] == "http://127.0.0.1:8083"

    def test_resolve_task_server_env_carries_business_base(self):
        """派发注入侧：resolve_task_server_env 必须带非空 GRAPE_SERVER_URL。"""
        from unittest.mock import patch
        from src.kernel.prompt_builder import resolve_task_server_env
        with patch.multiple(
            "src.kernel.prompt_builder",
            _resolve_business_base=lambda runtime_id=0: (BIZ, "server_base_url"),
            _resolve_server_url=lambda runtime_id=0: RT,
        ), patch("src.domains.mgmt.user.db.get_task_service_api_url_explicit",
                 return_value=""), \
             patch("src.domains.mgmt.user.db.get_task_gateway_base_url", return_value=""):
            env = resolve_task_server_env(7)
        assert env["GRAPE_SERVER_URL"] == BIZ


class TestCallSitesWiredToSharedGuard:
    """源级守卫：三条执行路径接线同一守卫（Issue #3482 教训：防双实现漂移）。"""

    def test_cloud_worker_fail_closed_on_missing(self):
        from src.domains.runtime.engine import cloud_worker as cw
        src = inspect.getsource(cw._cloud_execute_task)
        assert "ensure_task_business_base_env" in src
        assert 'where="cloud_worker"' in src
        # Issue #6700：缺失回 server_url_missing，degraded 回 server_url_degraded，均显式失败。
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
        # 仅远程 runtime（id 非 0）缺失才 fail-closed——本机由服务端基址兜底
        assert "if runtime_id:" in src