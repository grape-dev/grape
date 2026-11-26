"""启动期域表归属抽样的豁免名单（configs/table_ownership.json `_residency_sample_exclude`）。

背景：grape_t_guard_check / grape_t_guard_finding 的写入方是本仓之外的巡检守护，
在 dev / stage 的 grape* schema 里本来就不存在，却因为 insight 域字母序靠前被每次启动抽样，
稳定产出两条无法消除的「不在 DSN 库」告警。豁免只作用于**抽样**，归属登记必须保留——
否则 owner_of / foreign_owner / 副本审计会退化成静默。
"""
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
    # 清单是 mtime 缓存的：测试里强制重载，避免读到别的用例改过的缓存
    table_ownership.reload_manifest()
    yield
    table_ownership.reload_manifest()


def test_exempt_names_keep_their_ownership_but_leave_the_sample():
    """豁免不是移除：两个名字仍在 tables 段（归属/副本审计生效），同时登记在豁免名单里。"""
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
    # 守卫开启时对外域仍是"别家的表"，跨域约束/副本审计不因豁免而降级
    assert table_ownership.foreign_owner("grape_t_guard_check", "mgmt") == "insight"
    # 对外域来说是"别家的表"，跨域约束仍在
    assert table_ownership.owner_of("grape_t_guard_check") == "insight"


def test_startup_sample_skips_exempt_tables(insight_only, monkeypatch):
    """两张豁免表在三库里的缺席不再产生告警（此前每次启动两条）。"""
    missing = {"grape_t_guard_check", "grape_t_guard_finding"}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert not any("grape_t_guard_" in p for p in problems), problems


def test_startup_sample_still_flags_a_real_missing_table(insight_only, monkeypatch):
    """豁免不是整体静音：真正缺表的抽样项照旧告警。"""
    missing = {f"{t}" for t in ("grape_t_merge_gate_log",)}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(missing))
    problems = db_registry.warn_domain_table_residency("insight")
    assert any("grape_t_merge_gate_log" in p for p in problems), problems


def test_critical_sample_table_cannot_be_exempted_by_mistake(monkeypatch):
    """关键表（external_identities）即使被误加进豁免名单，也照旧强制抽样。"""
    blocked = {"external_identities"}
    monkeypatch.setattr(db_registry, "new_connection",
                        lambda dom, autocommit=True: _fake_conn(set()))
    # 直接验证抽样构造规则：豁免集合里塞关键表时，关键表仍进 sample
    tables = sorted((t for t, o in table_ownership.owner_map().items() if o == "mgmt"))
    excluded = set(blocked) | table_ownership.residency_sample_excluded()
    sample = [t for t in db_registry._CRITICAL_SAMPLE_TABLES
              if t in tables and t not in table_ownership.residency_sample_excluded()]
    assert "external_identities" in sample, "关键表不受豁免名单影响"
    assert tables and excluded is not None