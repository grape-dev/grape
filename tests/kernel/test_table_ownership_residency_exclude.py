from __future__ import annotations

import json
import pathlib

import pytest

from src.kernel import db_registry, table_ownership

_MANIFEST = pathlib.Path(__file__).resolve().parents[2] / "configs" / "table_ownership.json"


def _manifest() -> dict:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))


def _fake_conn(missing: set[str]):
    class _Cur:
        def __init__(self) -> None:
            self.table = ""

        def execute(self, sql, params=None):
            self.table = str((params or ("", ""))[1]).strip().lower() if params else ""
            return self

        def fetchone(self):
            return None if self.table in missing else ("yes",)

        def close(self):
            pass

    class _Conn:
        def __init__(self) -> None:
            self.cur = _Cur()

        def cursor(self):
            return self.cur

        def close(self):
            pass

    return _Conn()


@pytest.fixture()
def insight_only(monkeypatch):
    monkeypatch.setenv("GRAPE_DSN_INSIGHT", "mysql://u:***@db-host:3307/grape_test_insight")
    for k in ("GRAPE_DSN_MGMT", "GRAPE_DSN_RUNTIME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "insight")
    monkeypatch.setenv("GRAPE_DSN_MGMT", "mysql://u:***@db-host:3307/grape_test_mgmt")
    monkeypatch.setenv("GRAPE_DSN_RUNTIME", "mysql://u:***@db-host:3307/grape_test_runtime")
    table_ownership.reload_manifest()
    yield
    table_ownership.reload_manifest()


def test_exempt_names_keep_their_ownership_but_leave_the_sample():
    m = _manifest()
    for name in ("grape_t_guard_check", "grape_t_guard_finding"):
        assert m["tables"].get(name) == "insight", f"{name} 的归属不能丢（否则跨域守卫静默）"
        assert name in set(m["_residency_sample_exclude"]["tables"])


def test_owner_of_still_answers_for_exempt_tables(monkeypatch):
    monkeypatch.setenv("GRAPE_DDL_OWNER_GUARD", "1")
    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    """归属查询对豁免表仍然返回 owner——这是 F2 要求的覆盖不降级。"""
    assert table_ownership.owner_of("grape_t_guard_check") == "insight"
    assert table_ownership.owner_of("grape_t_guard_finding") == "insight"
    assert table_ownership.foreign_owner("grape_t_guard_check", "mgmt") == "insight"
    assert table_ownership.owner_of("grape_t_guard_check") == "insight"


def test_startup_sample_skips_exempt_tables(insight_only, monkeypatch):
    missing = {"grape_t_guard_check", "grape_t_guard_finding"}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert not any("grape_t_guard_" in p for p in problems), problems


def test_startup_sample_still_flags_a_real_missing_table(insight_only, monkeypatch):
    missing = {f"{t}" for t in ("grape_t_merge_gate_log",)}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert any("grape_t_merge_gate_log" in p for p in problems), problems


def test_critical_sample_table_cannot_be_exempted_by_mistake(monkeypatch, tmp_path):
    import json as _json
    import shutil

    manifest = _json.loads(_MANIFEST.read_text(encoding="utf-8"))
    manifest["_residency_sample_exclude"]["tables"] = (list(manifest["_residency_sample_exclude"]["tables"])
                                                      + ["external_identities"])
    target = tmp_path / "table_ownership.json"
    target.write_text(_json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(table_ownership, "_MANIFEST", target)
    monkeypatch.setenv("GRAPE_DSN_MGMT", "mysql://u:***@db-host:3307/grape_test_mgmt")
    monkeypatch.setenv("GRAPE_PROCESS_ROLE", "mgmt")
    table_ownership.reload_manifest()
    try:
        assert "external_identities" in table_ownership.residency_sample_excluded()
        monkeypatch.setattr(db_registry, "new_connection",
                            lambda dom, autocommit=True: _fake_conn({"external_identities"}))
        problems = db_registry.warn_domain_table_residency("mgmt")
        assert any("external_identities" in p for p in problems), (
            "关键表被写进豁免名单后仍必须被抽样并告警，否则 1146 实锤探针会静默失效")
    finally:
        table_ownership.reload_manifest()
        shutil.copyfile(_MANIFEST, target) if False else None
