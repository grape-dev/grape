"""兼容修复：管理台审计按真实动作事件类型落库 + 旧 admin_config_saved 查询兼容。"""
from __future__ import annotations

from src.domains.mgmt.auth.audit import (
    ADMIN_ACTION_EVENT_TYPES,
    ADMIN_CONFIG_LEGACY_EVENT_TYPES,
    EVENT_TYPES,
)


def test_admin_action_event_types_single_source():
    assert "admin_config_saved" not in ADMIN_ACTION_EVENT_TYPES
    assert ADMIN_CONFIG_LEGACY_EVENT_TYPES == frozenset({"admin_config_saved"}) | ADMIN_ACTION_EVENT_TYPES
    assert ADMIN_ACTION_EVENT_TYPES <= EVENT_TYPES
    assert "admin_config_saved" in EVENT_TYPES


def test_system_llm_upsert_logs_whitelisted_event_types(monkeypatch):
    import threading

    import src.domains.mgmt.admin.system_llm_routes as routes
    import src.domains.mgmt.auth.audit as audit_mod
    import src.kernel.crypto as crypto
    import src.kernel.sandbox_uid as suid
    import src.kernel.session_manager as sm

    events = []

    class _Cur:
        def __init__(self, row):
            self.row = row

        def execute(self, *_a, **_k):
            return self

        def fetchone(self):
            return self.row

    class _Db:
        def __init__(self, row):
            self._cur = _Cur(row)

        def cursor(self):
            return self._cur

        def commit(self):
            pass

    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc")
    monkeypatch.setattr(suid, "new_row_uid", lambda: "rid-new")
    monkeypatch.setattr(sm, "db_lock", threading.Lock())
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda ev, **_kw: events.append(ev))

    monkeypatch.setattr(sm, "db", _Db(None))
    routes.upsert_system_llm(
        routes.SystemLLMBody(engine_type="common", provider="openai", api_key="k"),
        admin={"id": 1, "username": "admin"})
    monkeypatch.setattr(sm, "db", _Db(("rid-existing", "enc")))
    routes.upsert_system_llm(
        routes.SystemLLMBody(engine_type="common", provider="openai", api_key=""),
        admin={"id": 1, "username": "admin"})

    assert events == ["admin_system_llm_created", "admin_system_llm_updated"]
    assert set(events) <= EVENT_TYPES


def test_new_event_types_are_registered():
    assert ADMIN_ACTION_EVENT_TYPES <= EVENT_TYPES
    assert "admin_config_saved" in EVENT_TYPES, "旧行类型仍需明确映射保留"


def test_legacy_admin_config_saved_actions_registered():
    assert "admin_config_saved" in ADMIN_CONFIG_LEGACY_EVENT_TYPES
    assert "admin_provider_created" in ADMIN_CONFIG_LEGACY_EVENT_TYPES
    assert "admin_worker_disabled" in ADMIN_CONFIG_LEGACY_EVENT_TYPES
