import inspect
import pytest
from fastapi import HTTPException
from src.domains.insight.routes import dashboard, observability
from src.domains.mgmt.routes import patrol, settings

MODULES = (observability, dashboard, patrol, settings)


def test_admin_contract_wrappers_delegate_and_accept_visibility_dependency():
    for mod in MODULES:
        fn = mod.require_admin
        params = inspect.signature(fn).parameters
        assert "_contract_visibility" in params
        assert "authorization" in params
        with pytest.raises(HTTPException) as exc:
            fn(request=None, authorization=None, _contract_visibility=None)
        assert exc.value.status_code == 401


def test_settings_admin_wrapper_is_not_shadowed(monkeypatch):
    called = {}

    def fake(request=None, authorization=None):
        called["args"] = (request, authorization)
        return {"role": "admin"}

    monkeypatch.setattr(settings, "_deps_require_admin", fake, raising=True)
    result = settings.require_admin(
        request="req", authorization="Bearer token", _contract_visibility=None
    )
    assert result == {"role": "admin"}
    assert called["args"] == ("req", "Bearer token")
