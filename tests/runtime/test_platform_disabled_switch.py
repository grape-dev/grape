"""[平台开关回归] GRAPESANDBOX_DISABLED_PLATFORMS 的上架/下架语义契约。

12-02 事故背景：devbox 已上架（E2E 验收+凭据表单平台差异化落地），但注册表的
disabled 默认值仍是 "devbox"（11-10 暂下架遗留）——控制台手工带 env 清空、worker
安装包不带，两端 adapter 注册表分叉：worker 侧 get_adapter('devbox') 恒 None，
模板扫描静默跳过，"no adapter for platform 'devbox' ... skipped" 每分钟刷屏，
沙箱引擎永远注册不上。修复：默认改为空（上架=默认不过滤），下架须显式设 env。
"""
import os

import pytest


@pytest.fixture()
def clean_env(monkeypatch):
    monkeypatch.delenv("GRAPESANDBOX_DISABLED_PLATFORMS", raising=False)
    yield


class TestPlatformDisabledSwitch:

    def test_devbox_registered_by_default(self, clean_env):
        """上架语义：不设 env → devbox 必须在注册表（默认不过滤）"""
        from src.domains.runtime.agents.sandbox import backends as _b
        _b.reload_registries()
        try:
            assert "devbox" in _b.get_cloud_platforms(), \
                "devbox 已上架：不设 GRAPESANDBOX_DISABLED_PLATFORMS 时必须在注册表"
            assert _b.get_adapter("devbox") is not None
        finally:
            _b.reload_registries()

    def test_explicit_disable_hides_platform(self, monkeypatch, clean_env):
        """下架语义：显式设 env → 注册表源头过滤生效（含 adapter 获取）"""
        from src.domains.runtime.agents.sandbox import backends as _b
        monkeypatch.setenv("GRAPESANDBOX_DISABLED_PLATFORMS", "devbox")
        _b.reload_registries()
        try:
            assert "devbox" not in _b.get_cloud_platforms()
            assert _b.get_adapter("devbox") is None
        finally:
            _b.reload_registries()

    def test_disable_default_is_empty(self):
        """源级棘轮：disabled 默认值不得再写死 'devbox'（下架须显式 env）"""
        import inspect
        from src.domains.runtime.agents.sandbox import backends as _b
        src = inspect.getsource(_b._build_registries)
        assert 'GRAPESANDBOX_DISABLED_PLATFORMS", "devbox"' not in src, \
            "devbox 已上架，注册表 disabled 默认值不得写死 devbox（显式 env 下架）"

    def test_install_worker_writes_clearing_env(self):
        """安装链棘轮：沙箱 worker 的 runtime.env 必须写 GRAPESANDBOX_DISABLED_PLATFORMS=
        （worker 按 platform 安装，自证平台可用；防部署环境显式下架挡掉模板扫描）"""
        s = open("scripts/install-worker.sh").read()
        assert "printf 'GRAPESANDBOX_DISABLED_PLATFORMS=\\n' >> \"$ENV_FILE\"" in s, \
            "sandbox worker 安装链必须清空 disabled 开关（SANDBOX_KEEP_DISABLED_PLATFORMS=1 逃生门除外）"
        assert "SANDBOX_KEEP_DISABLED_PLATFORMS" in s, "必须保留环境级下架逃生门"
