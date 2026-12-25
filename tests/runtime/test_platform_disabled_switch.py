import os

import pytest


@pytest.fixture()
def clean_env(monkeypatch):
    monkeypatch.delenv("GRAPESANDBOX_DISABLED_PLATFORMS", raising=False)
    yield


class TestPlatformDisabledSwitch:

    def test_devbox_registered_by_default(self, clean_env):
        from src.domains.runtime.agents.sandbox import backends as _b
        _b.reload_registries()
        try:
            assert "devbox" in _b.get_cloud_platforms(), \
                "devbox 已上架：不设 GRAPESANDBOX_DISABLED_PLATFORMS 时必须在注册表"
            assert _b.get_adapter("devbox") is not None
        finally:
            _b.reload_registries()

    def test_explicit_disable_hides_platform(self, monkeypatch, clean_env):
        from src.domains.runtime.agents.sandbox import backends as _b
        monkeypatch.setenv("GRAPESANDBOX_DISABLED_PLATFORMS", "devbox")
        _b.reload_registries()
        try:
            assert "devbox" not in _b.get_cloud_platforms()
            assert _b.get_adapter("devbox") is None
        finally:
            _b.reload_registries()

    def test_disable_default_is_empty(self):
        import inspect
        from src.domains.runtime.agents.sandbox import backends as _b
        src = inspect.getsource(_b._build_registries)
        assert 'GRAPESANDBOX_DISABLED_PLATFORMS", "devbox"' not in src, \
            "devbox 已上架，注册表 disabled 默认值不得写死 devbox（显式 env 下架）"

    def test_install_worker_writes_clearing_env(self):
        s = open("scripts/install-worker.sh").read()
        assert "printf 'GRAPESANDBOX_DISABLED_PLATFORMS=\\n' >> \"$ENV_FILE\"" in s, \
            "sandbox worker 安装链必须清空 disabled 开关（SANDBOX_KEEP_DISABLED_PLATFORMS=1 逃生门除外）"
        assert "SANDBOX_KEEP_DISABLED_PLATFORMS" in s, "必须保留环境级下架逃生门"
