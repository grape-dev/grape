import pytest


class TestManifestCapabilityImpl:

    @pytest.fixture()
    def cloud_adapters(self):
        from src.domains.runtime.agents.sandbox import backends as _b
        import os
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
        assert cloud_adapters, "cloud adapter registry must not be empty"
        for platform, adapter in cloud_adapters.items():
            caps = getattr(adapter, "MANIFEST", {}).get("capabilities", [])
            declared = "probe_engines" in caps
            has_public = callable(getattr(adapter, "probe_engines", None))
            has_shell = callable(getattr(adapter, "_probe_engines_shell", None))
            if declared:
                assert has_public, f"{platform}: MANIFEST declares probe_engines but probe_engines() missing"
                assert has_shell, f"{platform}: MANIFEST declares probe_engines but _probe_engines_shell() missing (worker calls it directly)"
            else:
                is_e2b_family = has_public and has_shell
                assert not is_e2b_family, \
                    f"{platform}: probe implementations exist but MANIFEST lacks 'probe_engines' (probe loop will silently skip)"

    def test_cubesandbox_devbox_share_base_impl(self, cloud_adapters):
        from src.domains.runtime.agents.sandbox.backends.cloud_base import E2BAdapterBase
        base_impl = E2BAdapterBase._probe_engines_shell
        for platform in ("cubesandbox", "devbox"):
            assert platform in cloud_adapters, f"{platform} must be registered"
            bound = cloud_adapters[platform]._probe_engines_shell
            impl = getattr(bound, "__func__", bound)
            assert impl is base_impl, \
                f"{platform} must not override the shared _probe_engines_shell"
