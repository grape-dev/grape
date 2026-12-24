"""Issue #6605 — db_setup 启动 schema 契约自检 ``_check_schema_contracts``。

契约（对应 docs/issue-6605/plan.md S3）：
  1. 缺契约列 → 每契约一条 ERROR（含表/列/期望迁移版本/修复命令），不抛异常
     （默认只告警不阻断启动）；
  2. ``GRAPE_SCHEMA_SELFCHECK_STRICT=1`` → 缺契约时抛错（fail-fast）；
  3. 探测自身异常 → 只 WARN（不伪装成缺列，与 #3897 identity 自检同口径）；
  4. 全部在位 → 不打 ERROR。

seam：注入 column_exists / relation_kind 探针（沿用 _check_identity_relations 的
注入模式）；rc 契约走 insight 域路由游标（与 token_resolver rc 读路径同源）。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from src.api import db_setup  # noqa: E402


def _probe_hit(cursor, table, column):
    return True


def _probe_miss(cursor, table, column):
    return False


def _probe_never(c, t, col=None):
    raise RuntimeError("probe exploded")


@pytest.fixture(autouse=True)
def _no_strict(monkeypatch):
    monkeypatch.delenv("GRAPE_SCHEMA_SELFCHECK_STRICT", raising=False)
    yield


def test_all_present_no_error(caplog):
    caplog.set_level("ERROR")
    missing = db_setup._check_schema_contracts(column_exists=_probe_hit,
                                               relation_kind=lambda c, t: "table")
    assert missing == []
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errs == []


def test_plugin_registry_scope_missing_logs_error(caplog):
    caplog.set_level("ERROR")
    missing = db_setup._check_schema_contracts(column_exists=_probe_miss,
                                               relation_kind=lambda c, t: "table")
    assert "grape_t_plugin_registry.scope" in missing
    assert "grape_t_plugin_registry.owner_id" in missing
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errs, "缺契约列必须打 ERROR"
    joined = " ".join(r.getMessage() for r in errs)
    assert "grape_t_plugin_registry" in joined
    assert "202612040006" in joined
    assert "domain_view_freshness" in joined


def test_strict_mode_fails_fast(monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_SCHEMA_SELFCHECK_STRICT", "1")
    caplog.set_level("ERROR")
    with pytest.raises(RuntimeError):
        db_setup._check_schema_contracts(column_exists=_probe_miss,
                                         relation_kind=lambda c, t: "table")


def test_probe_failure_only_warns(caplog):
    """探测异常只 WARN，绝不判缺列、不抛。"""
    caplog.set_level("WARNING")
    missing = db_setup._check_schema_contracts(column_exists=_probe_never,
                                               relation_kind=_probe_never)
    assert missing == []
    warns = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warns, "探测异常必须 WARN（不静默）"
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errs == []
