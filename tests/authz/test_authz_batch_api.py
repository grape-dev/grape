"""Batch role capability / key binding APIs must query once and surface failures."""

from __future__ import annotations

import pytest


def _seed(tmp_path, monkeypatch):
    from src.domains.authz import db, service

    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    db.reset()
    db.init()
    service.seed_min()
    return db, service


def test_bundle_batch_and_subject_bindings_query_once(tmp_path, monkeypatch):
    db, service = _seed(tmp_path, monkeypatch)
    try:
        service.create_bundle("batch-role", "", selector=None,
                              caps=["repo.code.read", "repo.code.push"], is_system=False)
        service.upsert_subject("key:1", "service")
        service.upsert_subject("key:2", "service")
        service.grant(subject_ref="key:1", bundle_code="batch-role",
                      scope_ref="org:acme", granted_by="system")
        service.grant(subject_ref="key:2", bundle_code="batch-role",
                      scope_ref="org:acme", granted_by="system")

        out = service.bundle_capability_details_batch(["batch-role", "repo-viewer"], "acme")
        assert set(out) == {"batch-role", "repo-viewer"}
        assert {i["code"] for i in out["batch-role"]["items"]} == {
            "repo.code.read", "repo.code.push",
        }
        with pytest.raises(ValueError, match="UNKNOWN_BUNDLE"):
            service.bundle_capability_details_batch(["missing-role"], "acme")

        rows = service.list_bindings_for_subjects(["key:1"], limit=None)
        assert len(rows) == 1
        assert rows[0]["subject_ref"] == "key:1"
        assert rows[0]["bundle_code"] == "batch-role"
        assert service.list_bindings_for_subjects([]) == []
    finally:
        db.reset()


def test_role_batch_endpoint_limit_and_failure(tmp_path, monkeypatch):
    db, service = _seed(tmp_path, monkeypatch)
    from src.api import authz_config

    monkeypatch.setattr(authz_config, "guard_scope", lambda *a, **k: None)
    try:
        ok = authz_config.role_capabilities_batch(
            codes="repo-viewer", org_id="acme", user={"id": "u1"},
        )
        assert "repo-viewer" in ok["items"]

        monkeypatch.setattr(authz_config, "ROLE_CAPABILITIES_BATCH_LIMIT", 1)
        limited = authz_config.role_capabilities_batch(
            codes="repo-viewer,org-owner", org_id="acme", user={"id": "u1"},
        )
        assert limited.status_code == 400
        assert b"ROLE_BATCH_LIMIT_EXCEEDED" in limited.body

        def boom(*_a, **_k):
            raise RuntimeError("db down")

        monkeypatch.setattr(authz_config.authz_local, "role_capabilities_batch", boom)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as raised:
            authz_config.role_capabilities_batch(
                codes="repo-viewer", org_id="acme", user={"id": "u1"},
            )
        assert raised.value.status_code == 503
        assert raised.value.detail["error_code"] == "AUTHZ_CAPABILITIES_UNAVAILABLE"
    finally:
        db.reset()


def test_batch_query_count_does_not_grow_with_role_count(tmp_path, monkeypatch):
    db, service = _seed(tmp_path, monkeypatch)
    try:
        codes = []
        for i in range(5):
            code = f"batch-role-{i}"
            service.create_bundle(code, "", selector=None,
                                  caps=["repo.code.read"], is_system=False)
            codes.append(code)
        service._invalidate_capability_catalog()
        real = db.conn()

        class _CountingConn:
            calls = 0

            def execute(self, sql, params=()):
                self.calls += 1
                return real.execute(sql, params)

            def commit(self):
                return real.commit()

        proxy = _CountingConn()
        monkeypatch.setattr(db, "conn", lambda: proxy)
        out = service.bundle_capability_details_batch(codes, "acme")
        assert set(out) == set(codes)
        assert all(i["code"] == "repo.code.read" for v in out.values() for i in v["items"])
        # bundle 列表 + 能力目录 + bundle_capability 批量，共 3 次，不随角色数线性增长
        assert proxy.calls <= 3
    finally:
        db.reset()

def test_bindings_for_subjects_can_carry_their_own_capabilities(tmp_path, monkeypatch):
    db, service = _seed(tmp_path, monkeypatch)
    try:
        service.create_bundle("key-1", "org-acme", selector=None,
                              caps=["repo.code.read"], is_system=False)
        service.upsert_subject("key:1", "service")
        service.grant(subject_ref="key:1", bundle_code="key-1",
                      scope_ref="org:org-acme", org_id="org-acme", granted_by="system")
        rows = service.list_bindings_for_subjects(["key:1"], with_capabilities=True)
        assert len(rows) == 1
        assert rows[0]["bundle_id"]
        assert [c["code"] for c in rows[0]["capabilities"]] == ["repo.code.read"]
        plain = service.list_bindings_for_subjects(["key:1"])
        assert "capabilities" not in plain[0]
    finally:
        db.reset()

def test_list_bindings_can_include_capabilities(tmp_path, monkeypatch):
    db, service = _seed(tmp_path, monkeypatch)
    try:
        service.create_bundle("admin-view-role", "", selector=None,
                              caps=["repo.code.read", "repo.code.push"], is_system=False)
        service.upsert_subject("grape:u1", "human")
        service.grant(subject_ref="grape:u1", bundle_code="admin-view-role",
                      scope_ref="org:acme", granted_by="system")
        rows = service.list_bindings(subject_ref="grape:u1", with_capabilities=True)
        assert len(rows) == 1 and rows[0]["bundle_id"]
        assert {c["code"] for c in rows[0]["capabilities"]} == {"repo.code.read", "repo.code.push"}
        plain = service.list_bindings(subject_ref="grape:u1")
        assert "capabilities" not in plain[0]
    finally:
        db.reset()

