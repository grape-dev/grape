
import importlib
import sys

import pytest

from src.domains.mgmt.routes import settings as settings_routes
from src.domains.runtime.engine import branch_guard as bg



def _rt(rt_id=1, name="opencode-local", model_name="", credential_id=0):
    return {"id": rt_id, "name": name, "model_name": model_name,
            "credential_id": credential_id}


@pytest.fixture()
def _restore_engine_model():
    yield
    sys.modules.pop("src.domains.runtime.engine.engine_model", None)
    sys.modules.pop("src.domains.mgmt.routes.settings", None)


def test_attach_engine_models_degrades_when_engine_model_import_fails(monkeypatch):
    from src.domains.runtime import public as runtime_public

    monkeypatch.delattr(runtime_public, "detect_engine_model", raising=False)
    warnings = []
    monkeypatch.setattr(settings_routes.log, "warning",
                        lambda msg, *a, **k: warnings.append(str(msg)))
    rts = [_rt(1, "opencode-local"), _rt(2, "hermes-remote")]
    settings_routes._attach_engine_models(rts)
    for rt in rts:
        assert "recent_models" in rt
        assert rt.get("model_source") != "local_config"
    assert any("engine_model import degraded" in w for w in warnings), warnings


def test_attach_engine_models_degrades_when_engine_model_call_fails(monkeypatch, _restore_engine_model):

    class _StaleModule:
        pass

    monkeypatch.setitem(sys.modules, "src.domains.runtime.engine.engine_model", _StaleModule)
    rts = [_rt(1, "opencode-local"), _rt(2, "hermes-remote")]
    settings_routes._attach_engine_models(rts)
    for rt in rts:
        assert "recent_models" in rt
        assert rt.get("model_source") != "local_config"


def test_attach_engine_models_attaches_local_config_model_when_import_ok(monkeypatch, _restore_engine_model):

    class _OkModule:
        @staticmethod
        def detect_engine_model(name):
            return "provider/model-x"

    monkeypatch.setitem(sys.modules, "src.domains.runtime.engine.engine_model", _OkModule)
    rts = [_rt(1, "opencode-local")]
    settings_routes._attach_engine_models(rts)
    assert rts[0]["model_name"] == "provider/model-x"
    assert rts[0]["model_source"] == "local_config"



def test_hook_dep_modules_use_canonical_paths():
    assert bg.HOOK_DEP_MODULES == ("src.kernel.lock", "src.kernel.session_manager")
    for name in bg.HOOK_DEP_MODULES:
        m = importlib.import_module(name)
        assert m.__name__ == name


def test_branch_guard_lease_apis_use_canonical_lock(monkeypatch):
    import src.kernel.lock as canonical_lock

    assert bg.LEASE_LOCK_MODULE == "src.kernel.lock"
    assert bg._lock_module() is canonical_lock

    calls = []

    def _spy(quiet=False):
        calls.append(quiet)
        return canonical_lock

    monkeypatch.setattr(bg, "_lock_module", _spy)
    monkeypatch.setattr(canonical_lock, "acquire_lock", lambda *a, **k: True)
    monkeypatch.setattr(canonical_lock, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(bg, "load_lease_state", lambda *a, **k: {})

    assert bg._lease_holder("t-1") == f"t-1:{canonical_lock._holder}"
    lease = bg.acquire_branch_lease("owner/repo", "feat/x", task_id="t-1")
    assert lease["ok"] is True
    assert lease["holder"] == f"t-1:{canonical_lock._holder}"
    bg.release_branch_lease("owner/repo", "feat/x", task_id="t-1")
    assert calls.count(False) == 2
    assert calls.count(True) >= 1


def test_missing_hook_deps_reports_canonical_names(monkeypatch, capsys, caplog):
    real_import = importlib.import_module

    def _fake_import(name, *a, **k):
        if name == "src.kernel.lock":
            raise ImportError("cannot import name lock from src.kernel")
        return real_import(name, *a, **k)

    monkeypatch.setattr(bg.importlib, "import_module", _fake_import)
    monkeypatch.setattr(bg.sys, "stdin",
                        __import__("io").StringIO("refs/heads/x l-sha refs/heads/x r-sha\n"))
    import logging
    with caplog.at_level(logging.WARNING, logger=bg.log.name):
        assert bg.hook_main(["gitcode:owner/repo"]) == 1
    err = capsys.readouterr().err
    assert "推送已阻断" in err and "--no-verify" in err
    assert "reason_code=dependency-unavailable" in err
    assert "src.kernel.lock" not in err
    assert "src.kernel.lock" in caplog.text
