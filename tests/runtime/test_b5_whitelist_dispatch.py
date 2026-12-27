import pytest


class TestImSessionValidCapability:
    def test_only_opencode_hermes(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        got = {c for c, d in reg.all().items()
               if d["capabilities"].get("im_session_valid")}
        assert got == {"opencode", "hermes", "aishell-dsh"}, f"im_session_valid 漂移: {got}"

    def test_handler_dispatch_by_capability(self, monkeypatch):
        import inspect
        from src.domains.runtime.im import handler_async
        src = inspect.getsource(handler_async)
        assert 'in ("opencode"' not in src, "handler_async 残留手抄引擎名白名单（B5 散点）"
        assert "im_session_valid" in src, "应按 descriptor capabilities 派生"


class TestSettingsNamePlatformWhitelist:
    def test_sandbox_engine_names_cover_cli_and_canonical(self):
        from src.domains.runtime.engine.descriptor import get_registry
        reg = get_registry()
        derived = set(reg.sandbox_engine_names())
        cli = {"hermes", "opencode", "codearts", "codex", "aishell"}
        assert cli <= derived, f"箱内 CLI 名漂移: {derived}"
        canonical = {c for c, d in reg.all().items()
                     if d["capabilities"].get("sandbox_installable")}
        assert derived == cli | canonical, f"引擎名白名单漂移: {derived}"

    def test_settings_no_hand_copied_tuple(self):
        import inspect
        from src.domains.mgmt.routes import settings
        src = inspect.getsource(settings)
        assert '"hermes", "opencode", "codearts", "codex", "aishell"' not in src, \
            "settings 残留手抄引擎名白名单（B5 散点）"
        assert "sandbox_engine_names" in src, "应按 registry 派生集合判定"
