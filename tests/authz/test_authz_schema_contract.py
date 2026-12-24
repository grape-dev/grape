"""authz 库结构契约：关键列必须在，无效列必须不在。"""

import pytest


@pytest.fixture()
def auth_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(tmp_path / "authz.sqlite"))
    from src.domains.authz import db

    db.reset()
    db.init()
    yield db.conn()
    db.reset()


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_binding_has_pin_and_exclusions(auth_db):
    cols = _columns(auth_db, "grape_t_auth_binding")
    for name in ("exclusions", "template_version", "caps_snapshot", "active_flag"):
        assert name in cols, f"binding 缺列：{name}"


def test_capability_has_narrowing_metadata(auth_db):
    cols = _columns(auth_db, "grape_t_auth_capability")
    for name in ("mutating", "requires_credential", "lifecycle", "min_tier"):
        assert name in cols, f"capability 缺列：{name}"


def test_subject_has_no_validity_window(auth_db):
    """M13：凭据有效期归认证侧，subject 不得再存 valid_until。"""
    cols = _columns(auth_db, "grape_t_auth_subject")
    assert "valid_until" not in cols
    for name in ("kind", "external_ref", "accountable", "origin"):
        assert name in cols


def test_bundle_has_no_scope_type(auth_db):
    """M8：包不带 scope，scope 只在绑定上。"""
    cols = _columns(auth_db, "grape_t_auth_bundle")
    assert "scope_type" not in cols
    assert {"selector", "version", "org_id"} <= cols


def test_table_set_is_eight(auth_db):
    names = {r[0] for r in auth_db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'grape_t_auth_%'"
    ).fetchall()}
    assert len(names) == 8
    assert "grape_t_auth_vcs_snapshot" in names
    assert "grape_t_auth_schema_migrations" not in names
    assert "grape_t_auth_org_repo" not in names