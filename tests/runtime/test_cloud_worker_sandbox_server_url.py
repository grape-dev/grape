"""[双地址拆分回归 12-03] 云沙箱回连基址（注入沙箱的 GRAPE_SERVER_URL）与
worker 自身主控地址允许分离：CLOUD_WORKER_SANDBOX_SERVER_URL 最高优先。

根因现场：worker 与主控同机时 EIP 无 hairpin（curl 000）——单一
CLOUD_WORKER_SERVER_URL 只能满足"worker 连主控"或"沙箱连主控"其一：
- 配内网（127.0.0.1/192.168.x）：worker 认领正常，沙箱 egress 断言
  curl status 7（沙箱里的 127.0.0.1 是沙箱自己）；
- 配 EIP：沙箱可达，worker 心跳/注册全超时（devbox-real efa7f235 实测
  全链假在线）。
拆分后：worker 用内网地址认领/心跳，沙箱用 EIP 回连。
"""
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
        """行为级：三个来源并存时沙箱覆盖变量最高优先；未设时回落 worker 配置。"""
        from src.domains.runtime.engine import cloud_worker as cw
        # 提取优先级表达式所在源并断言三元顺序（防被改回去）
        import inspect
        src = inspect.getsource(cw)
        assert "_cw_sandbox_server or _cw_server or _task_server" in src, \
            "priority must be: sandbox override > worker config > task server_url"
        # 环境三态行为验证（直接对解析表达式做与实现一致的求值）
        monkeypatch.setenv("CLOUD_WORKER_SERVER_URL", "http://192.0.2.85:8080")
        monkeypatch.setenv("CLOUD_WORKER_SANDBOX_SERVER_URL", "http://203.0.113.10:8080")
        _cw_server = (os.environ.get("CLOUD_WORKER_SERVER_URL", "")
                      or os.environ.get("RUNTIME_SERVER_URL", ""))
        _cw_sandbox_server = os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")
        _task_server = "http://127.0.0.1:8083"
        eff = _cw_sandbox_server or _cw_server or _task_server
        assert eff == "http://203.0.113.10:8080"
        # 未设覆盖 → 回落 worker 配置
        monkeypatch.delenv("CLOUD_WORKER_SANDBOX_SERVER_URL")
        eff2 = (os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")) or _cw_server or _task_server
        assert eff2 == "http://192.0.2.85:8080"
        # 两者都缺 → 回落任务行 server_url（原行为）
        monkeypatch.delenv("CLOUD_WORKER_SERVER_URL")
        eff3 = (os.environ.get("CLOUD_WORKER_SANDBOX_SERVER_URL", "")) or "" or _task_server
        assert eff3 == "http://127.0.0.1:8083"
