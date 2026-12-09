"""[MANIFEST 能力声明 ↔ 实现同步契约] adapter capabilities 里声明的每个
能力，adapter（或其基类）必须有对应可调用实现——反向亦然：探测链直接调用
`adapter._probe_engines_shell(inst)`（cloud_worker.py），若声明在而实现被删
（如基类重构漏迁），探测批会 AttributeError 而非被门控跳过。此前两处注释
自称"双向断言保证"但该断言并不存在（12-02 ponytail-review 抓出），本测试
把承诺落成硬检查——声明与实现任一方向漂移即红。
"""
import pytest


class TestManifestCapabilityImpl:

    @pytest.fixture()
    def cloud_adapters(self):
        from src.domains.runtime.agents.sandbox import backends as _b
        import os
        # 保险网：显式清空 disabled 开关（devbox 12-02 已默认上架，此处防环境级下架干扰契约）
        orig = os.environ.get("GRAPESANDBOX_DISABLED_PLATFORMS")
        os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = ""
        _b.reload_registries()
        yield {a.platform: a for a in _b.get_all_adapters()
               if getattr(a, "is_cloud", True)}
        if orig is None:
            os.environ.pop("GRAPESANDBOX_DISABLED_PLATFORMS", None)
        else:
            os.environ["GRAPESANDBOX_DISABLED_PLATFORMS"] = orig
        _b.reload_registries()

    def test_probe_engines_bidirectional(self, cloud_adapters):
        """双向：声明 probe_engines ⇔ probe_engines/_probe_engines_shell 可调用"""
        assert cloud_adapters, "cloud adapter registry must not be empty"
        for platform, adapter in cloud_adapters.items():
            caps = getattr(adapter, "MANIFEST", {}).get("capabilities", [])
            declared = "probe_engines" in caps
            has_public = callable(getattr(adapter, "probe_engines", None))
            has_shell = callable(getattr(adapter, "_probe_engines_shell", None))
            # 声明在 → 两个实现都必须在（worker 探测批两个都会调）
            if declared:
                assert has_public, f"{platform}: MANIFEST declares probe_engines but probe_engines() missing"
                assert has_shell, f"{platform}: MANIFEST declares probe_engines but _probe_engines_shell() missing (worker calls it directly)"
            else:
                # 实现在而声明缺 = 门控静默跳过（12-01 devbox 事故形态）——
                # E2BAdapterBase 子类继承即有实现，不声明等于探测永远不跑
                is_e2b_family = has_public and has_shell
                assert not is_e2b_family, \
                    f"{platform}: probe implementations exist but MANIFEST lacks 'probe_engines' (probe loop will silently skip)"

    def test_cubesandbox_devbox_share_base_impl(self, cloud_adapters):
        """cube/devbox 共享 E2BAdapterBase 同一探测实现（防未来一方覆写漂移）"""
        from src.domains.runtime.agents.sandbox.backends.cloud_base import E2BAdapterBase
        base_impl = E2BAdapterBase._probe_engines_shell
        for platform in ("cubesandbox", "devbox"):
            assert platform in cloud_adapters, f"{platform} must be registered"
            # 实例属性访问产生 bound method——identity 取 __func__ 与基类原函数比
            bound = cloud_adapters[platform]._probe_engines_shell
            impl = getattr(bound, "__func__", bound)
            assert impl is base_impl, \
                f"{platform} must not override the shared _probe_engines_shell"
