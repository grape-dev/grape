"""Global LLM credential isolation and CloudWorker guard tests."""
from unittest.mock import patch

from src.domains.runtime.agents.sandbox import llm_cred_selector as selector


def _row(provider, key="key", base="https://example/v1", model="model"):
    return (provider, key, base, model)


def test_global_mode_uses_system_credential_and_ignores_user():
    calls = {"user": 0, "system": 0}

    def _system(_engine):
        calls["system"] += 1
        return _row("system")

    def _user(*_a, **_kw):
        calls["user"] += 1
        return _row("user")

    with patch("src.domains.mgmt.public.system_llm_credential_row", side_effect=_system):
        with patch("src.domains.mgmt.public.user_llm_credential_row", side_effect=_user):
            with patch.object(selector, "decrypt", side_effect=lambda v: v):
                row, source = selector.select_llm_cred_ex(None, "u1", "hermes", mode="global")

    assert source == "system"
    assert row[0] == "system"
    assert calls["user"] == 0


def test_global_mode_fails_closed_without_system_credential():
    with patch("src.domains.mgmt.public.system_llm_credential_row", return_value=()):
        with patch("src.domains.mgmt.public.user_llm_credential_row", return_value=_row("user")):
            row, source = selector.select_llm_cred_ex(None, "u1", "hermes", mode="global")
    assert row is None
    assert source == ""


def test_user_mode_prefers_user_credential():
    calls = {"system": 0}

    def _system(_engine):
        calls["system"] += 1
        return _row("system")

    def _user(_cursor, kind, _owner, _engine, any_user=False):
        return _row("user")

    with patch("src.domains.mgmt.public.system_llm_credential_row", side_effect=_system):
        with patch.object(selector, "_cursor_llm_row", side_effect=_user):
            with patch.object(selector, "decrypt", side_effect=lambda v: v):
                row, source = selector.select_llm_cred_ex(object(), "u1", "hermes", mode="user")

    assert source == "user"
    assert row[0] == "user"
    assert calls["system"] == 0


def test_user_mode_falls_back_to_system_then_legacy_any_user():
    def _user(_cursor, _kind, _owner, _engine, any_user=False):
        if any_user:
            return _row("legacy")
        return None

    with patch.object(selector, "_system_row", return_value=None):
        with patch.object(selector, "_cursor_llm_row", side_effect=_user):
            with patch.object(selector, "decrypt", side_effect=lambda v: v):
                row, source = selector.select_llm_cred_ex(object(), "u1", "hermes", mode="user")

    assert source == "user"
    assert row[0] == "legacy"


def test_worker_guard_rejects_non_system_global_source():
    from src.domains.runtime.engine.cloud_worker import _is_global_llm_source_violation

    assert _is_global_llm_source_violation({"llm_scope": "global", "llm_cred_source": "user"})
    assert _is_global_llm_source_violation({"llm_scope": "global", "llm_cred_source": "repo"})
    assert _is_global_llm_source_violation({"llm_scope": "global", "llm_cred_source": ""})
    assert not _is_global_llm_source_violation({"llm_scope": "global", "llm_cred_source": "system"})
    assert not _is_global_llm_source_violation({"llm_scope": "user", "llm_cred_source": "user"})
    assert not _is_global_llm_source_violation({"llm_scope": "repo", "llm_cred_source": "repo"})

def test_new_engine_gets_wildcard_role_capability():
    from src.domains.runtime.engine.agent_tags import derive_agent_tags

    tags = derive_agent_tags("hermes", "user", [], engine_type="hermes")
    assert "all" in tags
    assert "engine:hermes" in tags
    assert "scope:user" in tags
    assert "scene:default" in tags
